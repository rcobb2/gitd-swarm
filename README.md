# gitd-swarm

Keeps a number of coding agents working through a list of tasks on one machine. Each gets a checkout and a branch of its
own from [gitd](https://github.com/rcobb2/gitd), so when one dies, the next attempt goes on from what it left.
Written in [Blood](https://github.com/anomalyco/blood).

```sh
gitd swarm run project tasks.txt --agents 20 --check './test.sh quick' -- your-agent -p '{task}'
```

`tasks.txt` has one task per line; `@file.md` takes the text from a file next to the list, `# ` starts a comment. The
task replaces `{task}` and is in `$GITD_TASK` too. The agent needs flags that let it work without asking anyone.

> **Status: young.** It has a large test suite but little real use, and Blood itself is pre-alpha.

## Install

You need Linux, `git`, a [gitd](https://github.com/rcobb2/gitd) with a keeper running, and Blood 0.0.25.

```sh
blood build -o gitd-swarm && mv gitd-swarm ~/.local/bin/     # anywhere on your PATH
gitd swarm help                                              # gitd finds it by its name
```

## What it does

- **A task is done** when the agent exits 0 with everything committed, the check passes and its branch is on the keeper.
  An agent that says it is done but left files uncommitted is tried again and told which.
- **A failed task** is tried again from its saved work (`--retries`, default 1). The next attempt finds the reason and the
  end of the log in `$GITD_LAST_ERROR`.
- **When several fail within seconds**, say because a login expired, it pauses, says why and tries one task at a time
  until agents work again. Those failures cost no retries.
- **What an agent leaves running** is ended with it, except a child that started a session of its own (`setsid`).
- **If the supervisor dies**, the agents carry on, and the next run picks them up. Two agents never work on one task.
- **Nothing is merged.** Review the branches, then `gitd land` them.

```sh
gitd swarm status                 # what runs or failed; --all: every task with its branch; --json
gitd swarm log project-tasks 7    # what the agent on task 7 printed
gitd swarm stop project-tasks     # or Ctrl-C: let running agents finish; again, or --now: end them, keep their work
```

Run the same command again to go on, after a stop, a crash or adding lines to the list; with `--retry-failed` it takes
up failed tasks again too. `gitd swarm help` lists the other options, and `gitd swarm skill` prints a guide for the
agents.

Dependencies are gitd's part: with `setup.project = npm ci` in `~/.gitd/config` every checkout is set up before its agent
starts, a few at a time. A setup that fails counts as trouble with the machine, not against the task.

## Limits

- One machine, Linux only.
- Checks run as soon as their agents finish, so up to `--agents` of them at the same time.
- Agents run as you. gitd's branch protection prevents accidents, not malice.

## Working on it

`DESIGN.md` describes the processes, files and crash rules. It uses only gitd's public commands (`gitd.blood` has all of
them). `./test.sh path/to/gitd` runs the tests, which kill every kind of process at random.

This code was written with AI assistance. MIT licensed.
