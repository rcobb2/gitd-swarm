# gitd-swarm design

Keeps N agents working through a list on one machine. It has no way of its own to run, save or recover: an attempt is
`gitd worker start|resume --json … -- gitd-swarm exec … -- cmd`, in its own session. Processes, outermost first:

- The **supervisor** (`run.blood`) only decides what runs next. One per swarm, held by a lock.
- The **runner** is the ordinary `gitd worker`: autosave, secrets and their masking, save and close.
- **exec** (`exec.blood`) is the worker's command: time limit, log limit, check, `gitd result`, outcome.
- The **agent** leads its own process group and has no stdin. When it ends, for whatever reason, the rest of its group
  is ended too. A child that starts a session of its own escapes this.

```
<root>/swarm/<name>/
    swarm.json                 repository, list file, supervisor's process, why it is paused
    swarm.lock, stop, stop-now
    tasks/<n>.json             state of a task; written only by the supervisor
    attempts/<n>.<a>.claim     exec's process and worker; made once, by a hard link
    attempts/<n>.<a>.agent     the agent's process; made once, by the process that becomes it or by a supervisor
                               giving up the attempt, and then no agent starts; `.check` is the same for the check
    attempts/<n>.<a>.outcome   how agent and check ended; written by exec
    attempts/<n>.<a>.result    what `worker --json` printed: whether it closed, and why not
    logs/<n>.<a>.log           first 16 MiB and last 256 KiB of output, masked by the runner
```

A task is its line in the list; its number stays the same when the list changes. Only `#` alone or before a space is a
comment. A swarm belongs to one list file unless `--name` says otherwise.

| State | Meaning |
|---|---|
| queued | to be started, or resumed after `not_before`: in its last checkout if that is still here, else from the keeper |
| running | an attempt was started; whether it still runs is read from its processes |
| closing | the agent is done, the checkout could not be closed; only closing is tried again, five times |
| done | agent exited 0, check passed, worker closed |
| failed | more failures than `--retries`; `--retry-failed` takes it up again, in its checkout if that is still here. One that never ran needs no asking |

**Crash rules.** `tasks/<n>.json` says `running` before anything is spawned. An agent runs only under its exec's
claim, and an attempt may be written off only by whoever holds its claim, so a supervisor that finds none takes it
and a late exec then does nothing. The same goes for the shell that becomes the agent and its `.agent` file. That is
what makes a second agent on one task impossible.

The worker's record names the agent too (`gitd worker hold`), and no checkout is closed while the process it names lives. So whatever dies
first, the order is always: the agent ends, its work is saved, the checkout goes.

- Supervisor killed: attempts go on to the end by themselves, limits and closing included. The next run waits for
  those alive and reads the files of those that ended. `stop --now` works without a supervisor, as exec looks for the file.
- Runner killed: the agent goes on; the supervisor closes the worker afterwards.
- Runner killed while a setup command still runs, before there is an agent: the setup is ended, the checkout closed.
- Exec killed: nobody can learn the agent's exit status, so the supervisor ends the agent, saves, closes and resumes.
  With no supervisor either, the agent runs until the next `run`. A group is only signalled if its leader is there with
  the start time and boot noted for it; then all of it is ended, also what ignores SIGTERM. Children of an agent that
  was gone before cannot be told from strangers and are left alone.
- Attempts cut off like this, by a signal to exec or by a reboot, cost no retry up to five times per task, with a
  growing wait from the second on.
- An unfinished merge or rebase, or work inside a submodule, fits in no snapshot. It is not on the keeper, but its
  checkout stays and the next attempt goes on in it (`gitd worker run`).
- Could not be started (keeper away, a lock, a failed `setup.<repo>`): waited for, doubling from `--wait` or 2 s, at no cost to the task. After
  seven tries in a row the task is given up.
- Ctrl-C and SIGTERM: the first starts nothing new, the second also ends the agents. SIGHUP is ignored.

A second Ctrl-C or `stop --now` also ends setups that still run; `stop --now` without a supervisor lets them finish, and
then no agent starts.

**Pause.** Three different tasks in a row failing within 10 seconds, or not starting at all, are taken for a broken
setup. They get their retries back, and one task at a time is tried after `--wait`, doubling. An agent that outlives
10 seconds or succeeds ends the pause; after six tries the run ends with exit status 3.

**Log.** The cut after 16 MiB waits for the end of the line, up to 1 MiB more, because the runner outside masks secrets
and would not know half of one. Only in a single line longer than that could one be split.

**Disk.** Before each start `df` is asked for the space at the root (`--min-free`). State that cannot be written is
kept in memory and tried again. A run told to stop does not wait for that, and the next one sees it as a crash.

**gitd.** `gitd.blood` holds every call to it: `url`, `worker start|resume|run --json -- cmd`, `worker ps|path --json`,
`worker close --drop-lock --json`, `worker hold` and `result add`. The one used is `$GITD_PROGRAM`, which `gitd swarm`
sets, else `gitd` on `PATH`. JSON fields that are not known are ignored. An attempt with no claim never got to its
agent, and the last `gitd: ` line of its log says why.

**Modules.** `tasks` the list and the files, `run` the supervisor, `exec` one attempt, `cli` commands and `status`,
`gitd` the interface, `system` processes and git, `words` command lines and text.
