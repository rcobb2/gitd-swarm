"""`gitd-swarm` with pretend agents, against a real `gitd serve`.

usage: python3 -I tests/run.py SWARM_BINARY GITD_BINARY [--rounds 25] [--seed N] [CASE ...]
The secrets case needs age and age-keygen on PATH, the real full disk needs unprivileged `unshare`.
"""
import argparse, collections, json, os, pathlib, pty, random, shutil, signal, socket, subprocess, sys, tempfile, threading, time

# What an agent does is written in its task: "<name> <behaviour>". It keeps a ledger outside the
# checkout, so that the test sees every start even when everything around it was killed.
AGENT = r'''#!/bin/sh
set -u
name=${GITD_TASK%% *}; what=${GITD_TASK#* }
[ "$1" = "$GITD_TASK" ] || { echo "argument is not the task"; exit 90; }
[ -z "$(cat)" ] || exit 91
if [ -e "$LEDGER/broken" ]; then echo "not logged in"; exit 1; fi
if ! mkdir "$LEDGER/live/$name" 2>/dev/null; then
  kill -0 "$(cat "$LEDGER/live/$name/pid")" 2>/dev/null && echo "$name" >> "$LEDGER/double"
fi
echo $$ > "$LEDGER/live/$name/pid"
echo "$name $GITD_ATTEMPT $GITD_WORKER" >> "$LEDGER/starts"
commits() { git log --format=%s | grep -c "^$name step" ; }
step() { git log --format=%s | grep -qx "$name step $1" && return
  echo "$1" > "$name.$1"; sleep "${2:-0.05}"; git add "$name.$1" && git commit -qm "$name step $1" || exit 92; }
first() { [ "$GITD_ATTEMPT" = 1 ]; }
case $what in
  work) step 1; step 2; git push -q ;;
  steady) step 1 1; step 2 1.5; git push -q ;;
  slow) step 1 0.3; step 2 0.3; step 3 0.3 ;;
  long) step 1; echo loose > loose; sleep 4; git add loose; step 2 ;;
  nothing) : ;;
  forgets) # The fix it was asked for is there, but not in the commit.
    step 1; if first; then echo ok > ok; exit 0; fi
    echo "$GITD_LAST_ERROR" | grep -q "^?? ok" || exit 97; git add ok; step 2 ;;
  careless) step 1; echo ok > ok ;;
  once) step 1; if first; then echo loose > loose; exit 3; fi
    [ "$(cat loose)" = loose ] && case $GITD_LAST_ERROR in "exit status 3"*"end of its log"*) :;; *) exit 93;; esac; git add loose; step 2 ;;
  always) step 1; exit 4 ;;
  killed) step 1; if first; then kill -9 $$; fi; echo "$GITD_LAST_ERROR" | grep -q "signal 9" || exit 94; step 2 ;;
  hang) step 1; echo loose > loose; if first; then sleep 1000 & echo $! > "$LEDGER/$name.child"; wait; fi
    [ -e loose ] || exit 95; git add loose; step 2 ;;
  stubborn) step 1; if first; then trap '' TERM; while :; do sleep 1; done; fi; step 2 ;;
  unchecked) step 1; first || { echo "$GITD_LAST_ERROR" | grep -q "no ok file" || exit 96; echo ok > ok; git add ok; step 2; } ;;
  secret) echo "the value is $TOKEN"; step 1 ;;
  edge) awk 'BEGIN { for (i = 0; i < 1100000; i++) print "key " ENVIRON["TOKEN"] }'; step 1 ;;
  full) head -c 16777000 /dev/zero | tr '\0' x; echo; head -c 300 /dev/zero | tr '\0' y; echo; echo THE-END; step 1 ;;
  loud) head -c 40000000 /dev/zero | tr '\0' x; echo; echo THE-END; step 1 ;;
  precious) step 1; echo keep > notes.keep ;;
  python) mkdir -p .venv/lib; echo lib > .venv/lib/x; echo .venv/ > .gitignore; git add .gitignore; git commit -qm "$name step 1" ;;
  deaf) step 1
    if first; then
      sh -c 'trap "" TERM; echo $$ > "$0"; while :; do echo x >> written; sleep 0.1; done' "$LEDGER/$name.child" > /dev/null 2>&1 &
      wait
    fi
    kill -0 "$(cat "$LEDGER/$name.child")" 2>/dev/null && echo "$name child" >> "$LEDGER/double"
    git add written; step 2 ;;
  halfway) if first; then
      echo base > both; git add both; git commit -qm "$name step 1"
      git checkout -qb other; echo other > both; git commit -qam "$name step 2"
      git checkout -q "$GITD_BRANCH"; echo mine > both; git commit -qam "$name step 3"
      git merge other; true
    else
      [ -e "$(git rev-parse --git-dir)/MERGE_HEAD" ] || exit 99
      echo resolved > both; git add both; git commit -qm merged; git branch -qD other
    fi ;;
  parent) kill $PPID; sleep 30 ;;
  late) step 1; if first; then exec > /dev/null 2>&1; trap 'step 2; echo loose > loose; exit 0' TERM; while :; do sleep 0.1; done; fi
    git log --format=%s | grep -qx "$name step 2" && [ -e loose ] || exit 98
    git add -A; git commit -qm loose ;;
  conflict) # Dies in the middle of a rebase or merge that has a conflict, half of it resolved.
    # Workers of one repository share their branch names, so this one has the task in it.
    if first; then
      echo base > both; echo base > two; git add both two; git commit -qm "$name step 1"
      git checkout -qb "$name-side"; echo other > both; echo other > two; git commit -qam "$name step 2"
      git checkout -q "$GITD_BRANCH"; echo mine > both; echo mine > two; git commit -qam "$name step 3"
      if [ "$name" = rebase ]; then git rebase "$name-side"; else git merge "$name-side"; fi
      echo resolved > both; git add both; kill -9 $$
    fi
    [ "$(cat both)" = resolved ] && grep -q "<<<<" two || exit 99
    echo resolved > two; git add two
    if [ "$name" = rebase ]; then GIT_EDITOR=true git rebase --continue; else git commit -qm "merged"; fi || exit 92
    git branch -qD "$name-side" ;;
  submodule) if first; then
      git -c protocol.file.allow=always submodule --quiet add "$SUBREPO" sub && git commit -qm "$name step 1"
      echo inside > sub/new; kill -9 $$
    fi
    [ "$(cat sub/new)" = inside ] || exit 99
    git -C sub add new && git -C sub commit -qm inside && git -C sub push -q origin HEAD:refs/heads/from-task || exit 92
    git add sub; git commit -qm "$name step 2" ;;
  locked) step 1; first && { : > "$(git rev-parse --git-dir)/index.lock"; kill -9 $$; }; step 2 ;;
  fill) git cat-file -e HEAD:blob 2>/dev/null || { head -c 6000000 /dev/urandom > blob && git add blob || exit 92; }
    step 1; step 2 ;;
  *) echo "unknown behaviour $what"; exit 97 ;;
esac
rm -r "$LEDGER/live/$name"
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def alive(pid):
    try:
        return pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] not in "ZX"
    except OSError:
        return False


class World:
    def __init__(self, swarm, binary, tmp, seed):
        self.swarm, self.binary, self.tmp, self.random = swarm, binary, tmp, random.Random(seed)
        bin = tmp / "bin"
        bin.mkdir()
        (bin / "gitd").symlink_to(binary)
        (bin / "gitd-swarm").symlink_to(swarm)
        self.keeper, self.root = tmp / "keeper", tmp / "alpha"
        self.bare = self.keeper / "repos" / "proj.git"
        self.port, tail = free_port(), free_port()
        self.env = {"PATH": f"{bin}:{os.environ['PATH']}", "HOME": str(tmp), "TMPDIR": str(tmp), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C",
                    **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}}
        for root, text in ((self.keeper, f"role = keeper\nlocal_port = {self.port}\ntailnet_port = {tail}\nnode = keep\nmaintenance = off\n"),
                           (self.root, f"node = alpha\npeer = k=http://localhost:{self.port}\n")):
            root.mkdir()
            (root / "config").write_text(text)
        self.agent = tmp / "agent"
        self.agent.write_text(AGENT)
        self.agent.chmod(0o755)
        self.gitd("--root", self.keeper, "init", "proj")
        self.serve()
        seed_dir = tmp / "seed"
        self.git("init", "-q", "-b", "main", seed_dir)
        (seed_dir / ".gitignore").write_text("*.o\n*.keep\n.venv/\n")
        self.git("add", "-A", cwd=seed_dir)
        self.git("commit", "-qm", "seed", cwd=seed_dir)
        self.git("push", "-q", f"http://localhost:{self.port}/proj", "main", cwd=seed_dir)

    def serve(self):
        self.server = subprocess.Popen([self.binary, "--root", self.keeper, "serve"], env=self.env, stdout=subprocess.PIPE,
                                       stderr=open(self.tmp / "serve.log", "ab"))
        assert b"serving" in self.server.stdout.readline()

    def stop_serving(self):
        self.server.terminate()
        self.server.wait(15)

    def run(self, *args, code=0, cwd=None, env=None, timeout=300, inp=None):
        r = subprocess.run([str(a) for a in args], cwd=cwd or self.tmp, env={**self.env, **(env or {})}, capture_output=True, text=True,
                           errors="replace", timeout=timeout, input=inp)
        assert code is None or r.returncode == code, f"{args} -> {r.returncode}, wanted {code}\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}"
        return r

    def git(self, *args, **k):
        return self.run("git", *args, **k).stdout.strip()

    def gitd(self, *args, **k):
        return self.run(self.binary, *args, **k)


class Swarm:
    """One list of tasks with a ledger of what its agents did."""
    def __init__(self, world, name, tasks, root=None):
        self.w, self.name, self.root = world, name, root or world.root
        self.ledger = world.tmp / f"{name}.ledger"
        (self.ledger / "live").mkdir(parents=True)
        self.list = world.tmp / f"{name}.txt"
        self.env = {"LEDGER": str(self.ledger)}
        self.write(tasks)

    def attempts(self, kind):
        """The process ids noted in the files of this kind, by "<task>.<attempt>"."""
        found = {}
        for p in (self.root / "swarm" / self.name / "attempts").glob(f"*.{kind}"):
            found[p.name.rsplit(".", 1)[0]] = json.loads(p.read_text())["pid"]
        return found

    def runner(self, number):
        path = self.root / "swarm" / self.name / "tasks" / f"{number:04}.json"
        return json.loads(path.read_text())["runner"] if path.exists() else 0

    def write(self, tasks):
        self.list.write_text("# tasks\n\n" + "\n".join(tasks) + "\n")

    def argv(self, *options, agents=4):
        # The value first, so that a case can override it.
        wait = () if "--wait" in options else ("--wait", "0")
        return [str(x) for x in (self.w.swarm, "--root", self.root, "run", "proj", self.list, "--name", self.name,
                                 "--agents", agents, "--min-free", "1M", *wait, *options, "--", self.w.agent, "{task}")]

    def run(self, *options, agents=4, code=0, timeout=300):
        return self.w.run(*self.argv(*options, agents=agents), code=code, env=self.env, timeout=timeout)

    def start(self, *options, agents=4):
        out = open(self.w.tmp / f"{self.name}.out", "ab")
        return subprocess.Popen(self.argv(*options, agents=agents), env={**self.w.env, **self.env}, cwd=self.w.tmp, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=out, start_new_session=True)

    def out(self):
        return (self.w.tmp / f"{self.name}.out").read_text()

    def cmd(self, *args, **k):
        return self.w.run(self.w.swarm, "--root", self.root, *args, **k)

    def status(self):
        return json.loads(self.cmd("status", self.name, "--json").stdout)

    def tasks(self):
        return {t["title"].split()[0]: t for t in self.status()["tasks"]}

    def states(self):
        return dict(collections.Counter(t["state"] for t in self.status()["tasks"]))

    def starts(self):
        path = self.ledger / "starts"
        return [line.split() for line in path.read_text().splitlines()] if path.exists() else []

    def live(self):
        pids = []
        for p in self.ledger.glob("live/*/pid"):
            try:
                pids.append(int(p.read_text()))
            except (OSError, ValueError):
                pass
        return [p for p in pids if alive(p)]

    def steps(self, name, want, branch=None):
        """Exactly these steps are on the keeper, once each: nothing lost, nothing done twice."""
        branch = branch or self.tasks()[name]["branch"]
        got = [s for s in self.w.git("log", "--format=%s", branch, cwd=self.w.bare).splitlines() if s.startswith(f"{name} step")]
        assert sorted(got) == [f"{name} step {i + 1}" for i in range(want)], (name, branch, got)

    def clean(self):
        assert not (self.ledger / "double").exists(), "two agents on one task: " + (self.ledger / "double").read_text()
        left = [r["id"] for r in json.loads(self.w.gitd("--root", self.root, "worker", "ps", "--json").stdout)]
        assert not left, f"checkouts left: {left}"
        assert not self.live(), "agents left running"


def until(what, fn, secs=60):
    end = time.time() + secs
    while time.time() < end:
        if value := fn():
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def hundred(w):
    s = Swarm(w, "hundred", [f"t{i} {'steady' if i % 10 else 'nothing'}" for i in range(100)])
    seen, over = [], threading.Event()

    def watch():
        while not over.is_set():
            seen.append(len(s.live()))
            time.sleep(0.02)
    watcher = threading.Thread(target=watch)
    watcher.start()
    began = time.time()
    try:
        s.run(agents=20, timeout=600)
    finally:
        over.set()
        watcher.join()
    assert s.states() == {"done": 100}
    assert 12 <= max(seen) <= 20, max(seen)
    assert len(s.starts()) == 100 and len({n for n, _, _ in s.starts()}) == 100
    tasks = s.tasks()
    for i in range(100):
        s.steps(f"t{i}", 2 if i % 10 else 0, tasks[f"t{i}"]["branch"])
    text = s.cmd("status", s.name, "--all").stdout
    assert text.count("no commits") == 10 and text.count("2 commits") == 90, text[:2000]
    s.clean()
    print(f"     100 tasks in {time.time() - began:.0f}s, at most {max(seen)} agents at work")
    assert not s.run().stdout.count("start "), "a finished list started something"
    lines = s.list.read_text().splitlines()[2:]
    s.write(lines[1:] + ["extra work"])
    s.run()
    assert len(s.starts()) == 101 and s.starts()[-1][0] == "extra"


def failures(w):
    s = Swarm(w, "failures", ["a once", "b work", "c always", "d killed", "e hang", "f work", "g stubborn", "h work", "@more/j.md"])
    (w.tmp / "more").mkdir()
    (w.tmp / "more" / "j.md").write_text("j work\n")
    r = s.run("--timeout", "3", agents=3, code=1)
    t = s.tasks()
    assert {n for n in t if t[n]["state"] == "failed"} == {"c"} and len(t) == 9, r.stdout
    for name, steps in dict(a=2, b=2, c=1, d=2, e=2, f=2, g=2, h=2, j=2).items():
        s.steps(name, steps)
    assert (t["c"]["attempt"], t["c"]["error"], t["e"]["attempt"]) == (2, "exit status 4", 2), (t["c"], t["e"], r.stdout)
    assert "timed out after 3s" in r.stdout and "killed by signal 9" in r.stdout
    assert not alive(int((s.ledger / "e.child").read_text())), "a child outlived its agent"
    assert f"take up with: gitd worker resume proj {t['c']['worker']}" in s.cmd("status", s.name).stdout
    assert "attempt 1 of task" in s.cmd("log", s.name, t["a"]["task"], "--attempt", "1").stdout
    s.clean()
    before = len(s.starts())
    s.run("--timeout", "3", code=1)
    assert len(s.starts()) == before, "a failed task was started again unasked"
    s.run("--timeout", "3", "--retry-failed", code=1)
    assert len(s.starts()) == before + 2 and s.tasks()["c"]["attempt"] == 4
    for bad in (["--agents", "0"], ["--timeout", "2d"], ["--agents", "x"]):
        assert w.run(*s.argv(*bad), code=None).returncode in (1, 2), bad
    r = w.run(*s.argv()[:-1], "-p={task}", code=1, env=s.env)
    assert "argument of its own" in r.stderr


def checks(w):
    # Only what is committed gets landed, so a check that passes on the rest proves nothing.
    s = Swarm(w, "forgets", ["f forgets", "g careless"])
    r = s.run("--check", "[ -e ok ]", code=1)
    t = s.tasks()
    assert (t["f"]["state"], t["f"]["attempt"], t["g"]["state"], t["g"]["attempt"]) == ("done", 2, "failed", 2), r.stdout
    assert "?? ok" in t["g"]["error"], t["g"]
    s.steps("f", 2)
    s.clean()
    s = Swarm(w, "checks", ["good unchecked"])
    s.run("--check", "[ -e ok ] || { echo no ok file; exit 5; }")
    t = s.tasks()["good"]
    assert t["state"] == "done" and t["attempt"] == 2
    s.steps("good", 2)
    out = s.cmd("log", s.name, "1", "--attempt", "1").stdout
    assert "check: " in out and "no ok file" in out
    found = []
    for oid in w.git("rev-list", t["branch"], cwd=w.bare).splitlines():
        found += json.loads(w.gitd("--root", w.root, "result", "list", oid, "--repo", "proj", "--json").stdout)
    assert sorted(r["status"] for r in found) == ["fail", "pass"] and all(r["name"] == "check" for r in found), found
    s.clean()


def closing(w):
    """The agent is done but its checkout has something only the owner may throw away."""
    s = Swarm(w, "closing", ["p precious", "q work"])
    r = s.run(code=1)
    assert "notes.keep" in s.tasks()["p"]["error"], s.tasks()["p"]
    t = s.tasks()["p"]
    assert t["state"] == "failed" and "ignored files" in t["error"] and t["attempt"] == 1, (t, r.stdout)
    assert f"gitd worker close {t['worker']}" in s.cmd("status", s.name).stdout
    (w.root / "work" / "proj" / t["worker"] / "notes.keep").unlink()
    s.run()
    assert s.tasks()["p"]["state"] == "done" and len(s.starts()) == 2, "the agent was run again only to close"
    s.clean()
    s = Swarm(w, "tools", ["v python"])
    s.run()
    s.clean()


def pausing(w):
    s = Swarm(w, "pausing", [f"p{i} work" for i in range(30)])
    broken = s.ledger / "broken"
    broken.touch()
    r = s.run(agents=5, code=3)
    tried = r.stdout.count("start ") + r.stdout.count("resume ")
    assert tried <= 16, f"{tried} agents burnt\n{r.stdout}"
    assert "paused: " in r.stdout and "exit status 1" in r.stdout and "giving up" in r.stdout, r.stdout
    assert s.states() == {"queued": 30}, s.states()
    p = s.start("--wait", "2", agents=5)
    until("the pause", lambda: "paused: " in s.out())
    assert "paused" in s.cmd("status", s.name).stdout
    broken.unlink()
    assert p.wait(240) == 0, s.out()
    assert "agents work again" in s.out() and s.states() == {"done": 30}
    for i in range(30):
        s.steps(f"p{i}", 2)
    s.clean()
    # A keeper that is away is the same kind of trouble.
    s = Swarm(w, "away", [f"k{i} work" for i in range(6)])
    w.stop_serving()
    try:
        p = s.start("--wait", "2")
        until("the pause", lambda: "paused: " in s.out() and "could not start" in s.out())
    finally:
        w.serve()
    assert p.wait(240) == 0, s.out()
    assert s.states() == {"done": 6}


def crashes(w, rounds):
    """Kills the supervisor every round, and anything else at random, then goes on."""
    count, agents = 24, 6
    s = Swarm(w, "crashes", [f"c{i} slow" for i in range(count)])
    dir, killed = w.root / "swarm" / s.name, collections.Counter()
    options = ("--retries", "100")

    def targets():
        found = []
        for kind in ("claim", "agent"):
            for p in dir.glob(f"attempts/*.{kind}"):
                try:
                    pid = json.loads(p.read_text())["pid"]
                except (OSError, ValueError):
                    continue
                if pid and alive(pid):
                    found.append((kind, pid))
        for p in dir.glob("tasks/*.json"):
            t = json.loads(p.read_text())
            if t["state"] == "running" and alive(t["runner"]):
                found.append(("runner", t["runner"]))
        return found

    for round in range(rounds):
        p = s.start(*options, agents=agents)
        end = time.time() + w.random.uniform(0.02, 2.5)
        while time.time() < end:
            assert len(s.live()) <= agents, "too many agents"
            if w.random.random() < 0.15 and (all := targets()):
                kind = w.random.choice(sorted({k for k, _ in all}))
                pid = w.random.choice([p for k, p in all if k == kind])
                try:
                    os.kill(pid, signal.SIGKILL)
                    killed[kind] += 1
                except ProcessLookupError:
                    pass
            time.sleep(0.05)
        if p.poll() is None:
            p.kill()
            killed["supervisor"] += 1
        p.wait()
        assert not (s.ledger / "double").exists(), "two agents on one task"
        s.cmd("status", s.name)
        if s.states() == {"done": count}:
            s = s if round + 1 == rounds else grow(s, count := count + 12)
    s.run(*options, agents=agents, timeout=600)
    assert s.states() == {"done": count}, s.states()
    tasks = s.tasks()
    for i in range(count):
        s.steps(f"c{i}", 3, tasks[f"c{i}"]["branch"])
    s.clean()
    print(f"     {count} tasks, {len(s.starts())} starts, killed {dict(killed)}")


def grow(s, count):
    s.write([f"c{i} slow" for i in range(count)])
    return s


def adoption(w):
    """What the supervisor started goes on without it, and is waited for, not started again."""
    s = Swarm(w, "adoption", ["x long", "y long", "z work"])
    p = s.start(agents=2)
    until("two agents", lambda: len(s.live()) == 2)
    r = w.run(*s.argv(), code=1, env=s.env)
    assert "already running" in r.stderr
    p.kill()
    p.wait()
    assert "Its supervisor is gone" in s.cmd("status", s.name).stdout
    out = s.run(agents=2).stdout
    assert "2 already running" in out and sorted(n for n, _, _ in s.starts()) == ["x", "y", "z"], (out, s.starts())
    assert s.states() == {"done": 3}
    s.clean()
    # The agent's own keeper of time dies: the agent is ended, and its work resumed.
    s = Swarm(w, "orphan", ["o hang"])
    p = s.start()
    claim = until("the claim", lambda: next(iter((w.root / "swarm" / "orphan" / "attempts").glob("*.claim")), None))
    until("work", lambda: (s.ledger / "o.child").exists())
    os.kill(json.loads(claim.read_text())["pid"], signal.SIGKILL)
    assert p.wait(120) == 0, s.out()
    assert "interrupted" in s.out() and not alive(int((s.ledger / "o.child").read_text()))
    s.steps("o", 2)
    s.clean()


def late_shell(w):
    """An attempt is given up while the shell that is to become its agent is still coming up."""
    s = Swarm(w, "lateshell", ["s long"])
    fake = w.tmp / "slow-sh"
    fake.mkdir()
    real = shutil.which("sh")
    (fake / "sh").write_text(f"""#!{real}
case "$*" in *swarm-agent*) if mkdir {fake}/once 2>/dev/null; then sleep 3; : > {fake}/late; exec > /dev/null 2>&1; fi ;; esac
exec {real} "$@"
""")
    (fake / "sh").chmod(0o755)
    s.env["PATH"] = f"{fake}:{w.env['PATH']}"
    p = s.start()
    until("the slow shell", lambda: (fake / "once").exists())
    os.kill(s.attempts("claim")["0001.1"], signal.SIGKILL)
    assert p.wait(60) == 0, s.out()
    until("the late shell", lambda: (fake / "late").exists())
    time.sleep(0.5)
    assert [a for _, a, _ in s.starts()] == ["2"], (s.starts(), s.out())
    s.steps("s", 2)
    s.clean()


def self_kill(w):
    """An agent that ends what runs it is not started for ever."""
    s = Swarm(w, "selfkill", ["k parent", "l work"])
    p, began = s.start("--retries", "0", "--wait", "1"), time.time()
    try:
        until("the end", lambda: p.poll() is not None, 60)
    finally:
        p.kill()
    assert p.returncode == 1 and s.tasks()["k"]["state"] == "failed" and s.tasks()["l"]["state"] == "done", s.out()
    assert len(s.starts()) == 7 and time.time() - began > 10, (len(s.starts()), s.out())
    s.clean()


def lists(w):
    s = Swarm(w, "lists", ["#412 work", "#", "# a comment", "b work", "b work", "@missing.md", "c work"])
    r = s.run(code=1)
    assert "skipped 3 comments, 1 duplicate" in r.stdout, r.stdout
    assert {n: t["state"] for n, t in s.tasks().items()} == {"#412": "done", "b": "done", "@missing.md": "failed", "c": "done"}
    assert "missing.md" in s.cmd("status", s.name).stdout.split("last", 1)[1]
    (w.tmp / "missing.md").write_text("m work\n")
    s.run()
    assert s.states() == {"done": 4} and len(s.starts()) == 4
    text = s.cmd("status", s.name).stdout
    assert "4 done" in text and "--all" in text and "#412" not in text, text
    assert "#412" in s.cmd("status", s.name, "--all").stdout
    # A task file that changed after its task was done is a new task. Another check is only pointed out.
    brief = w.tmp / "brief.md"
    brief.write_text("p work\n")
    s = Swarm(w, "briefs", ["@brief.md"])
    s.run()
    brief.write_text("q work\n")
    assert "1 done, 0 failed" in s.run().stdout and [n for n, _, _ in s.starts()] == ["p", "q"]
    assert "1 of the done tasks passed a different check" in s.run("--check", "true").stdout and len(s.starts()) == 2
    # Agents have nothing to start from in an empty repository.
    for want in ("the keeper has no repository empty", "push a first commit"):
        r = w.run(w.swarm, "--root", w.root, "run", "empty", s.list, "--agents", "1", "--", w.agent, "{task}", env=s.env, code=1)
        assert want in r.stderr, r.stderr
        w.run(w.binary, "--root", w.keeper, "init", "empty", code=None)
    # Two lists of one name are two swarms.
    (w.tmp / "one").mkdir()
    (w.tmp / "two").mkdir()
    for d in ("one", "two"):
        (w.tmp / d / "same.txt").write_text(f"{d} work\n")
    argv = lambda d, *name: [a for a in (w.swarm, "--root", w.root, "run", "proj", w.tmp / d / "same.txt", *name,
                                         "--agents", "2", "--min-free", "1M", "--wait", "0", "--", w.agent, "{task}")]
    w.run(*argv("one"), env=s.env)
    r = w.run(*argv("two"), env=s.env, code=1)
    assert "one/same.txt" in r.stderr and "--name" in r.stderr, r.stderr
    w.run(*argv("two", "--name", "other"), env=s.env)
    s.clean()


def not_starting(w):
    """A keeper that is away is waited for, at no cost to the task."""
    lost = w.tmp / "lost"
    lost.mkdir()
    (lost / "config").write_text(f"node = lost\npeer = k=http://localhost:{free_port()}\n")
    never = Swarm(w, "never", ["n work"], root=lost)
    n = never.start("--retries", "0")
    s = Swarm(w, "waiting", ["a work"])
    many = Swarm(w, "manywaiting", [f"m{i} work" for i in range(4)])
    w.stop_serving()
    try:
        p, m = s.start("--retries", "0"), many.start("--retries", "0")
        time.sleep(8)
    finally:
        w.serve()
    assert p.wait(60) == 0, s.out()
    assert s.states() == {"done": 1} and "could not start" in s.out(), s.out()
    assert m.wait(120) == 0 and many.states() == {"done": 4} and "paused: " in many.out(), many.out()
    s.clean()
    assert n.wait(240) == 1, never.out()
    assert "giving up" in never.out() and "could not start" in never.cmd("status", "never").stdout, never.out()
    assert never.states() == {"failed": 1} and never.starts() == []


def retrying(w):
    s = Swarm(w, "retrying", ["c always", "d work"])
    r = s.run("--retries", "0", code=1)
    assert "--retry-failed" in r.stdout, r.stdout
    r = s.run("--retries", "0", code=1)
    assert len(s.starts()) == 2, "a failed task was started again unasked"
    s.run("--retries", "0", "--retry-failed", code=1)
    assert [a for n, a, _ in s.starts() if n == "c"] == ["1", "2"], s.starts()


def last_words(w):
    """With exec dead the agent still works: its checkout stays until it has ended and been saved."""
    s = Swarm(w, "lastwords", ["w late"])
    p = s.start()
    until("the agent", lambda: (s.ledger / "live" / "w" / "pid").exists())
    checkout = w.root / "work" / "proj" / s.starts()[0][2]
    until("step 1", lambda: "w step 1" in w.git("log", "--format=%s", cwd=checkout))
    p.kill()
    p.wait()
    runner = s.runner(1)
    os.kill(s.attempts("claim")["0001.1"], signal.SIGKILL)
    until("the runner's end", lambda: not alive(runner))
    assert s.live() and checkout.exists(), "the checkout was deleted under its agent"
    (checkout / "after").write_text("written after exec was killed")
    s.run()
    s.steps("w", 2)
    t = s.tasks()["w"]
    assert t["attempt"] == 2
    saved = [r for r in w.git("for-each-ref", "--format=%(refname)", "refs/heads/agent", cwd=w.bare).splitlines()
             if r.endswith("/_saved") and t["worker"] in r or r.endswith(f"{s.starts()[0][2]}/_saved")]
    assert any("after" in w.git("ls-tree", "-r", "--name-only", r, cwd=w.bare).splitlines() for r in saved), saved
    s.clean()


def runner_killed(w):
    """The runner is dead, its command is not: the attempt goes on."""
    s = Swarm(w, "norunner", ["r long"])
    p = s.start()
    until("the agent", lambda: len(s.live()) == 1)
    os.kill(s.runner(1), signal.SIGKILL)
    assert p.wait(60) == 0, s.out()
    assert len(s.starts()) == 1 and s.tasks()["r"]["attempt"] == 1, (s.starts(), s.out())
    s.steps("r", 2)
    s.clean()


def strays(w):
    """The runner dies between making its worker and starting the command."""
    root = w.tmp / "strays"
    root.mkdir()
    (root / "config").write_text((w.root / "config").read_text())
    records, hit = root / "work" / "proj", 0
    for n in range(12):
        s = Swarm(w, f"stray{n}", [f"y{n} work"], root=root)
        p = s.start()
        end = time.time() + 20
        while time.time() < end and p.poll() is None:
            names = [f for f in os.listdir(records) if f.endswith(".json")] if records.exists() else []
            if not names:
                continue
            runner = next((r for r in [s.runner(1)] if r), 0)
            if runner:
                os.kill(runner, signal.SIGSTOP)
                try:
                    waiting = json.loads((records / names[0]).read_text())["pid"] == 0
                except (OSError, ValueError):
                    waiting = False
                os.kill(runner, signal.SIGKILL if waiting else signal.SIGCONT)
                hit += waiting
            break
        assert p.wait(60) == 0, s.out()
        s.steps(f"y{n}", 2)
        s.clean()
        if hit >= 2:
            return
    assert hit, "never caught a runner in between"


def unfinished(w):
    """Killed in the middle of a conflict or with work in a submodule, which no snapshot can hold."""
    sub = w.tmp / "subrepo"
    w.git("init", "-q", "-b", "main", sub)
    w.git("commit", "-q", "--allow-empty", "-m", "sub", cwd=sub)
    s = Swarm(w, "unfinished", ["rebase conflict", "merge conflict", "sub submodule", "lock locked"])
    s.env["SUBREPO"] = str(sub)
    s.env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"})
    s.run(agents=2)
    assert s.states() == {"done": 4} and all(t["attempt"] == 2 for t in s.tasks().values()), s.tasks()
    tasks = s.tasks()
    for name in ("rebase", "merge"):
        assert w.git("show", f"{tasks[name]['branch']}:both", cwd=w.bare) == w.git("show", f"{tasks[name]['branch']}:two", cwd=w.bare) == "resolved"
        s.steps(name, 3)
    s.steps("sub", 2)
    s.steps("lock", 2)
    s.clean()


def deaf_child(w):
    """The agent ends on TERM, a child of it does not: it is gone too before the next attempt."""
    s = Swarm(w, "deaf", ["o deaf", "t deaf"])
    p = s.start("--timeout", "4")
    for name in "ot":
        until("the child", lambda: (s.ledger / f"{name}.child").exists())
    # Task 1 loses its exec, task 2 runs out of time.
    os.kill(s.attempts("claim")["0001.1"], signal.SIGKILL)
    assert p.wait(90) == 0, s.out()
    assert not any(alive(int((s.ledger / f"{n}.child").read_text())) for n in "ot"), "a child outlived its agent"
    for name in "ot":
        s.steps(name, 2)
    s.clean()


def half_merged(w):
    """An agent that says it is done in the middle of a merge gets its checkout back when asked for."""
    s = Swarm(w, "halfmerged", ["h halfway"])
    s.run("--retries", "0", code=1)
    t = s.tasks()["h"]
    where, text = w.root / "work" / "proj" / t["worker"], s.cmd("status", s.name).stdout
    assert t["state"] == "failed" and str(where) in text and f"gitd worker run {t['worker']} -- " in text, text
    assert "not on the keeper yet" in text, text
    s.run("--retries", "0", code=1)
    assert len(s.starts()) == 1, "the agent was run again unasked"
    s.run("--retry-failed")
    assert [x[2] for x in s.starts()] == [t["worker"]] * 2, s.starts()
    s.steps("h", 3)
    s.clean()


def on_terminal(s, *options, agents, through_gitd=False):
    """Runs the swarm as a shell would: with a terminal whose Ctrl-C goes to its whole group."""
    pid, fd = pty.fork()
    if pid == 0:
        os.environ.clear()
        os.environ.update({**s.w.env, **s.env})
        os.chdir(s.w.tmp)
        argv = s.argv(*options, agents=agents)
        if through_gitd:
            argv = [s.w.binary, *argv[1:3], "swarm", *argv[3:]]
        os.execv(argv[0], argv)
    seen = []

    def read():
        try:
            while data := os.read(fd, 4096):
                seen.append(data.decode(errors="replace"))
        except OSError:
            pass
    threading.Thread(target=read, daemon=True).start()
    return pid, fd, lambda: "".join(seen)


def ctrl_c(w):
    s = Swarm(w, "once", ["a long", "b long", "c work", "d work"])
    pid, fd, seen = on_terminal(s, agents=2, through_gitd=True)
    until("two agents", lambda: len(s.live()) == 2)
    os.write(fd, b"\x03")
    until("the notice", lambda: "stopping: starting nothing new" in seen())
    assert len(s.live()) == 2, "Ctrl-C reached the agents"
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 130, seen()
    assert s.states() == {"done": 2, "queued": 2} and len(s.starts()) == 2, seen()
    s.clean()
    s.run()
    assert s.states() == {"done": 4}
    s = Swarm(w, "twice", ["a hang", "b hang", "c work"])
    pid, fd, seen = on_terminal(s, agents=2)
    until("both children", lambda: (s.ledger / "a.child").exists() and (s.ledger / "b.child").exists())
    began = time.time()
    os.write(fd, b"\x03")
    until("the notice", lambda: "stopping: starting nothing new" in seen())
    os.write(fd, b"\x03")
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 130 and time.time() - began < 60, seen()
    assert not any(alive(int((s.ledger / f"{n}.child").read_text())) for n in "ab")
    assert s.states() == {"queued": 3}
    s.clean()
    s.run()
    for name in "ab":
        s.steps(name, 2)
        assert s.tasks()[name]["attempt"] == 2


def stop_command(w):
    s = Swarm(w, "stop", ["a long", "b hang", "c work"])
    p = s.start(agents=2)
    until("two agents", lambda: len(s.live()) == 2)
    s.cmd("stop", s.name)
    until("the notice", lambda: "stopping: starting nothing new" in s.out())
    until("a to finish", lambda: s.tasks()["a"]["state"] == "done")
    s.cmd("stop", s.name, "--now")
    assert p.wait(60) == 130 and s.states() == {"done": 1, "queued": 2}, s.out()
    # Without a supervisor it still reaches the agents.
    s = Swarm(w, "headless", ["h hang"])
    p = s.start()
    until("the child", lambda: (s.ledger / "h.child").exists())
    p.kill()
    p.wait()
    s.cmd("stop", s.name, "--now")
    until("the end", lambda: s.states() == {"interrupted": 1})
    s.clean()
    s.run()
    s.steps("h", 2)


def low_disk(w):
    """`df` says the disk is nearly full, then that it is not."""
    s = Swarm(w, "lowdisk", [f"d{i} work" for i in range(4)])
    fake = w.tmp / "fake-df"
    fake.mkdir()
    (fake / "free").write_text("1000")
    (fake / "df").write_text(f'#!/bin/sh\necho Filesystem blocks Used Available Capacity Mounted\necho "a disk 9 9 $(cat {fake}/free) 99% /"\n')
    (fake / "df").chmod(0o755)
    s.env["PATH"] = f"{fake}:{w.env['PATH']}"
    p = s.start("--min-free", "2M")
    until("the notice", lambda: "low disk space" in s.out())
    time.sleep(1.5)
    assert not s.starts() and "low disk space" in s.cmd("status", s.name).stdout
    (fake / "free").write_text("9000000")
    assert p.wait(120) == 0, s.out()
    assert s.states() == {"done": 4}


def full_disk(w):
    """A disk that really fills up under the agents: nothing is lost once there is room again."""
    if subprocess.run(["unshare", "-rm", "true"], capture_output=True).returncode:
        return "no unprivileged unshare"
    s = Swarm(w, "fulldisk", [f"f{i} fill" for i in range(6)], root=w.tmp / "small")
    s.root.mkdir()
    listing, script = w.tmp / "small.json", w.tmp / "small.sh"
    gitd = f"{w.binary} --root {s.root}"
    run = " ".join("'" + a.replace("'", "'\\''") + "'" for a in s.argv("--min-free", "0", "--retries", "2", agents=3))
    script.write_text(f"""set -u
mount -t tmpfs -o size=60m none {s.root} && cp {w.root}/config {s.root}/config
head -c 38000000 /dev/zero > {s.root}/filler
timeout 60 {run} > {w.tmp}/small.1 2>&1; echo "first $?" >> {w.tmp}/small.1
rm {s.root}/filler; mount -o remount,size=300m none {s.root} || exit 99
{run.replace("'2'", "'9'")} > {w.tmp}/small.2 2>&1; code=$?
{w.swarm} --root {s.root} status fulldisk --json > {listing}; {gitd} worker ps --json > {w.tmp}/small.ps
exit $code
""")
    r = w.run("unshare", "-rm", "sh", script, env=s.env, code=None, timeout=400)
    first, second = (w.tmp / "small.1").read_text(), (w.tmp / "small.2").read_text()
    assert r.returncode == 0, (first[-2500:], second[-2500:], r.stderr[-1500:])
    assert "first 0" not in first, "the disk was never full"
    tasks = {t["title"].split()[0]: t for t in json.loads(listing.read_text())["tasks"]}
    assert all(t["state"] == "done" for t in tasks.values()), tasks
    for name, t in tasks.items():
        s.steps(name, 2, t["branch"])
    assert not (s.ledger / "double").exists()


def output(w):
    s = Swarm(w, "loud", ["l loud"])
    s.run()
    log = s.cmd("log", s.name, "1").stdout
    assert len(log) < 18_100_000 and "bytes left out here" in log and "THE-END" in log
    s = Swarm(w, "full", ["f full"])
    s.run()
    log = s.cmd("log", s.name, "1").stdout
    assert "bytes left out here" not in log and "y" * 300 + "\nTHE-END" in log, "nothing was left out"
    if not (shutil.which("age") and shutil.which("age-keygen")):
        return "no age"
    value = "s3cr3t-" + os.urandom(12).hex()
    w.gitd("--root", w.root, "secret", "init")
    w.gitd("--root", w.root, "secret", "set", "TOKEN", "--repo", "proj", inp=value)
    s = Swarm(w, "masked", ["m secret", "e edge"])
    s.run("--secret", "TOKEN")
    assert "the value is ***" in s.cmd("log", s.name, "1").stdout
    odd = {line for line in s.cmd("log", s.name, "2").stdout.splitlines() if line.startswith("key") or "s3cr" in line}
    assert odd == {"key ***"}, f"the log was cut inside a secret: {odd}"
    for p in (w.root / "swarm" / "masked").rglob("*"):
        assert not p.is_file() or value not in p.read_text(errors="replace"), p
    s.clean()


def setups(w):
    """An install that fails says nothing about the task: it costs no retry and no agent starts."""
    s, config, down = Swarm(w, "setups", ["a once", "b work"]), (w.root / "config").read_text(), w.tmp / "registry-down"
    (w.root / "config").write_text(config + f"setup.proj = [ ! -e {down} ] || {{ echo no registry; exit 1; }}; mkdir -p .venv; date > .venv/dep\n")
    down.touch()
    try:
        p = s.start("--retries", "1", "--check", "[ -e .venv/dep ]")
        until("the complaint", lambda: "the setup failed (exit status 1)" in s.out())
        assert not s.starts()
        down.unlink()
        until("the first agent", lambda: s.starts())
        down.touch()  # The second attempt of `a` resumes loose work and meets a broken setup first.
        time.sleep(6)
        down.unlink()
        assert p.wait(120) == 0, s.out()
    finally:
        (w.root / "config").write_text(config)
    s.steps("a", 2)
    s.steps("b", 2)
    assert "no registry" in s.cmd("log", s.name, "1", "--attempt", "1").stdout
    s.clean()
    # Stopped, or its runner killed, while the setup runs: it is ended, and nothing stays behind.
    s, mark = Swarm(w, "slowsetup", ["a work"]), w.tmp / "slow-setup"
    (w.root / "config").write_text(config + f"setup.proj = [ -e {mark}.off ] || {{ echo $$ > {mark}; sleep 60; }}\n")
    try:
        p, began = s.start(), time.time()
        until("the setup", lambda: mark.exists() and mark.read_text())
        s.cmd("stop", s.name, "--now")
        assert p.wait(30) == 130 and s.states() == {"queued": 1} and not s.starts() and not alive(int(mark.read_text())), s.out()
        s.clean()
        mark.unlink()
        p = s.start()
        until("the setup", lambda: mark.exists() and mark.read_text())
        setup = int(mark.read_text())
        pathlib.Path(f"{mark}.off").touch()
        os.kill(s.runner(1), signal.SIGKILL)
        assert p.wait(50) == 0 and s.states() == {"done": 1} and not alive(setup), s.out()
    finally:
        (w.root / "config").write_text(config)
    s.clean()


def same_text(w):
    """Giving up an attempt during its setup leaves others alone that work on a task of the same text."""
    config, slow = (w.root / "config").read_text(), w.tmp / "slow"
    busy = Swarm(w, "busy", ["z long"])
    try:
        (w.root / "config").write_text(config + f"setup.proj = mkdir {slow} || exit 0; sleep 60\n")
        again = Swarm(w, "again", ["z long"])
        q = again.start()
        until("the setup", slow.exists)
        time.sleep(1.1)
        p = busy.start("--retries", "0")
        until("the agent", lambda: busy.live())
        again.cmd("stop", again.name, "--now")
        assert q.wait(60) == 130, again.out()
        assert p.wait(60) == 0 and busy.states() == {"done": 1} and len(busy.starts()) == 1, busy.out()
        # A failed setup that left a repository of its own: what is kept is named.
        (w.root / "config").write_text(config + "setup.proj = git init -q dep; git -C dep commit -q --allow-empty -m x; exit 1\n")
        kept = Swarm(w, "kept", ["k work"])
        q = kept.start()
        until("the notice", lambda: "its checkout was kept" in kept.out())
        kept.cmd("stop", kept.name)
        q.wait(60)
        assert "gitd worker close " in kept.cmd("status", kept.name).stdout, kept.out()
        for r in json.loads(w.gitd("--root", w.root, "worker", "ps", "--json").stdout):
            shutil.rmtree(w.root / "work" / "proj" / r["id"] / "dep")
            w.gitd("--root", w.root, "worker", "close", r["id"])
    finally:
        (w.root / "config").write_text(config)
    busy.clean()


def upgraded(w):
    """The program is replaced while an agent works, and an unreadable record of another repository lies about."""
    old, bad = w.swarm, w.root / "work" / "elsewhere"
    new = w.tmp / "gitd-swarm-installed"
    shutil.copy(old, new)
    (bad / "store.git").mkdir(parents=True)
    (bad / "x-y-1.json").write_text("")
    try:
        w.swarm = str(new)
        s = Swarm(w, "upgraded", ["u long"])
        p = s.start("--check", "true", "--retries", "0")
        until("the agent", lambda: s.live())
        shutil.copy(old, f"{new}.next")
        os.replace(f"{new}.next", new)
        assert p.wait(60) == 0, s.out()
        assert s.states() == {"done": 1}
    finally:
        w.swarm = old
        shutil.rmtree(bad)
    s.clean()


CASES = [hundred, failures, checks, closing, pausing, adoption, late_shell, self_kill, lists, not_starting, retrying, last_words,
         runner_killed, strays, unfinished, deaf_child, half_merged, crashes, ctrl_c, stop_command, low_disk, full_disk, output, setups, same_text, upgraded]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("swarm", type=lambda p: str(pathlib.Path(p).resolve()))
    parser.add_argument("binary", type=lambda p: str(pathlib.Path(p).resolve()))
    parser.add_argument("--rounds", type=int, default=25)
    parser.add_argument("--seed", type=int, default=random.randrange(1 << 30))
    parser.add_argument("cases", nargs="*")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="gitd-swarmrun-"))
    failed, w = [], None
    print(f"seed {args.seed}")
    try:
        w = World(args.swarm, args.binary, tmp, args.seed)
        for case in CASES:
            if args.cases and case.__name__ not in args.cases:
                continue
            began = time.time()
            try:
                partly = case(w, args.rounds) if case is crashes else case(w)
                print(f"ok   {case.__name__} ({time.time() - began:.1f}s)" + (f", partly skipped: {partly}" if partly else ""), flush=True)
            except Exception:
                import traceback
                failed.append(case.__name__)
                print(f"FAIL {case.__name__}: {traceback.format_exc()[-3500:]}", flush=True)
    finally:
        # Agents live in sessions of their own, so they are found by the directory they work for.
        for p in pathlib.Path("/proc").glob("[0-9]*/environ"):
            try:
                if f"LEDGER={tmp}".encode() in p.read_bytes():
                    os.kill(int(p.parent.name), signal.SIGKILL)
            except OSError:
                pass
        if w:
            w.server.kill()
        if failed:
            print(f"left {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"{'FAILED: ' + ' '.join(failed) if failed else 'all passed'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
