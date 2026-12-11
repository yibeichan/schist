// SPDX-FileCopyrightText: 2026 Yibei Chen
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Hub refusals against real git (#541).
 *
 * classifyPushFailure's other tests classify a string we wrote or a stub's
 * echo, which validates it against our model of git's output. After #537 a
 * family of permanent refusals (a silent exit 1, a crash, a missing
 * interpreter, an unparseable vault.yaml) is detected only by git's own
 * "(pre-receive hook declined)" wrapper, so these tests push to a real bare
 * hub and classify what git really prints.
 *
 * The first block writes its own hooks and needs only git. The second runs
 * the hub's real pre-receive hook, which is python3 importing schist: it needs
 * the schist CLI and its python on PATH (the full-suite job puts the worktree
 * venv there) and says so when they are missing.
 *
 * Git wording these tests depend on: the "(pre-receive hook declined)" wrapper,
 * `died of signal 9` (hook killed by a signal) and `cannot exec` (missing
 * interpreter). If a git upgrade rewords one, update the classifier
 * (isAclRejection and its patterns in src/tools.ts) and then these
 * expectations; do not loosen the assertions to pass.
 *
 * The #538 test pins current behavior: git ignores a non-executable hook, so
 * the push succeeds with no refusal. It will fail when #538 is fixed, and
 * should then be changed to expect the refusal.
 */
import { execFile as execFileCb, execFileSync, spawn } from "node:child_process";
import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import { classifyPushFailure } from "../src/tools.js";

const execFile = promisify(execFileCb);

// Isolate git from the developer's own configuration (core.hooksPath,
// commit.gpgsign, url.insteadOf, ...) so the hooks written here are the ones
// that run.
const emptyGitConfig = path.join(os.tmpdir(), "schist-hubrefusal-empty-gitconfig-" + process.pid);
beforeAll(async () => {
  await fs.writeFile(emptyGitConfig, "");
});
afterAll(async () => {
  await fs.rm(emptyGitConfig, { force: true });
});
function gitEnv(extra: Record<string, string | undefined> = {}): NodeJS.ProcessEnv {
  const env: Record<string, string | undefined> = {
    ...process.env,
    GIT_CONFIG_GLOBAL: emptyGitConfig,
    GIT_CONFIG_NOSYSTEM: "1",
    ...extra,
  };
  for (const k of Object.keys(env)) if (env[k] === undefined) delete env[k];
  return env as NodeJS.ProcessEnv;
}
const gitx = (args: string[], opts: { cwd?: string } = {}) =>
  execFile("git", args, { ...opts, env: gitEnv() });

type PushResult = { ok: boolean; code?: number; stdout: string; stderr: string };

async function pushMain(work: string, env: NodeJS.ProcessEnv, timeout: number): Promise<PushResult> {
  try {
    const r = await execFile("git", ["push", "origin", "main"], { cwd: work, env, timeout });
    return { ok: true, code: 0, stdout: r.stdout, stderr: r.stderr };
  } catch (e) {
    const err = e as { code?: number; stdout?: string; stderr?: string };
    return { ok: false, code: err.code, stdout: err.stdout ?? "", stderr: err.stderr ?? "" };
  }
}

describe("hub refusals against real git (#541)", () => {
  const dirs: string[] = [];
  afterAll(async () => {
    for (const d of dirs) await fs.rm(d, { recursive: true, force: true });
  });

  /** A bare hub with the given pre-receive script and a clone with one commit to push. */
  async function hubWithHook(script: string | null, mode = 0o755) {
    const root = await fs.mkdtemp(path.join(os.tmpdir(), "schist-hubclass-"));
    dirs.push(root);
    const hub = path.join(root, "hub.git");
    await gitx(["init", "--bare", "--initial-branch=main", hub]);
    if (script !== null) {
      const hook = path.join(hub, "hooks", "pre-receive");
      await fs.writeFile(hook, script);
      await fs.chmod(hook, mode);
    }
    const work = path.join(root, "work");
    await gitx(["clone", hub, work]);
    await gitx(["config", "user.email", "t@t"], { cwd: work });
    await gitx(["config", "user.name", "t"], { cwd: work });
    await fs.mkdir(path.join(work, "notes"));
    await fs.writeFile(path.join(work, "notes", "a.md"), "# a\n");
    await gitx(["add", "."], { cwd: work });
    await gitx(["commit", "-m", "a"], { cwd: work });
    return { hub, work, root };
  }

  const push = (work: string) => pushMain(work, gitEnv(), 60000);

  // The family #537 left resting on git's "(pre-receive hook declined)" alone:
  // nothing schist-specific is in these, so git's own wording is the evidence.
  // "$$" in the kill script below is the shell's own pid.
  test.each([
    ["a hook that exits 1 with no output", "#!/bin/sh\nexit 1\n", null],
    [
      "a hook that prints a traceback and exits 1",
      "#!/bin/sh\necho 'Traceback (most recent call last):' >&2\necho 'ModuleNotFoundError: schist' >&2\nexit 1\n",
      null,
    ],
    // The echo after the kill never runs; git's "died of signal" line proves
    // the hook was signalled rather than exiting 1 on its own.
    ["a hook killed by a signal", "#!/bin/sh\nkill -KILL $$\necho survived >&2\nexit 1\n", /died of signal 9/],
    ["a hook whose interpreter is missing (env)", "#!/usr/bin/env schist-no-such-interpreter-xyz\nx\n", /No such file or directory/],
    ["a hook whose interpreter is missing (direct)", "#!/nonexistent/interp\nx\n", /cannot exec/],
  ])("%s is acl-rejected, as git actually words it", async (_name, script, evidence) => {
    const { work } = await hubWithHook(script as string);
    const out = await push(work);
    expect(out.ok).toBe(false);
    if (evidence) expect(out.stderr).toMatch(evidence as RegExp);
    expect(out.stderr).not.toContain("survived");
    // Pin git's wording, not ours: the sole evidence is the wrapper.
    expect(out.stderr).toContain("(pre-receive hook declined)");
    expect(classifyPushFailure(out)).toBe("acl-rejected");
  }, 30000);

  test("a hook's REJECTED line reaches the classifier through git's remote: prefix", async () => {
    const { work } = await hubWithHook("#!/bin/sh\necho 'REJECTED: push contains out-of-scope writes' >&2\nexit 1\n");
    const out = await push(work);
    expect(out.stderr).toMatch(/^remote: REJECTED: push contains out-of-scope writes/m);
    expect(classifyPushFailure(out)).toBe("acl-rejected");
  }, 30000);

  test("a hook's ERROR: timed out diffing line is transport, not a refusal", async () => {
    const { work } = await hubWithHook("#!/bin/sh\necho 'ERROR: timed out diffing aaa..bbb — the hub may be under load; please retry the push.' >&2\nexit 1\n");
    const out = await push(work);
    expect(out.stderr).toContain("(pre-receive hook declined)");
    expect(classifyPushFailure(out)).toBe("transport");
  }, 30000);

  test("a hook that is not executable is ignored by git, so there is no refusal to classify (#538)", async () => {
    const { work } = await hubWithHook("#!/bin/sh\nexit 1\n", 0o644);
    const out = await push(work);
    expect(out.ok).toBe(true);
  }, 30000);

  test("report-status lost mid-stream: a flushed REJECTED line still wins over the hang-up", async () => {
    // Deterministic ordering: the hook prints the refusal, then waits for a
    // marker file that this test creates only after it has read the line from
    // git's stderr, and only then kills receive-pack.
    const root = await fs.mkdtemp(path.join(os.tmpdir(), "schist-hubclass-marker-"));
    dirs.push(root);
    const marker = path.join(root, "seen");
    const { work } = await hubWithHook(
      "#!/bin/sh\necho 'REJECTED: push contains out-of-scope writes' >&2\n" +
        "i=0\nwhile [ ! -f '" + marker + "' ] && [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done\n" +
        "kill -9 $PPID\n",
    );
    const out = await new Promise<PushResult>((resolve) => {
      const child = spawn("git", ["push", "origin", "main"], { cwd: work, env: gitEnv() });
      let stderr = "";
      let stdout = "";
      const guard = setTimeout(() => child.kill("SIGKILL"), 45000);
      child.stdout.on("data", (d) => { stdout += d; });
      child.stderr.on("data", (d) => {
        stderr += d;
        if (/^remote: REJECTED:/m.test(stderr)) void fs.writeFile(marker, "");
      });
      child.on("close", (code) => {
        clearTimeout(guard);
        resolve({ ok: code === 0, code: code ?? undefined, stdout, stderr });
      });
    });
    expect(out.stderr).toContain("the remote end hung up");
    expect(out.stderr).toMatch(/^remote: REJECTED:/m);
    expect(classifyPushFailure(out)).toBe("acl-rejected");
  }, 60000);

  test("report-status lost mid-stream with no flushed line is indistinguishable from a dropped connection", async () => {
    // Pins the limit the issue worries about: when the refusal text never
    // arrived, "transport" (retriable) is the only honest verdict.
    const { work } = await hubWithHook("#!/bin/sh\nkill -9 $PPID\n");
    const out = await push(work);
    expect(out.stderr).toContain("the remote end hung up");
    expect(classifyPushFailure(out)).toBe("transport");
  }, 30000);
});

describe("the real schist pre-receive hook refuses, and the classifier agrees (#541)", () => {
  const dirs: string[] = [];
  afterAll(async () => {
    for (const d of dirs) await fs.rm(d, { recursive: true, force: true });
  });

  // Fail with the cause, not with a hub-init traceback: the hook is python3
  // importing schist, so both the CLI and that import must resolve on PATH.
  beforeAll(() => {
    try {
      execFileSync("schist", ["--help"], { stdio: "pipe", env: gitEnv() });
      execFileSync("python3", ["-c", "import schist.pre_receive"], { stdio: "pipe", env: gitEnv() });
    } catch (e) {
      const err = e as { stderr?: Buffer | string; message: string };
      throw new Error(
        "these tests run the real pre-receive hook and need the schist CLI and a python3 that can " +
          "import schist on PATH (put the repo's .venv/bin first): " + String(err.stderr || err.message),
      );
    }
  });

  async function realHub() {
    const root = await fs.mkdtemp(path.join(os.tmpdir(), "schist-hubreal-"));
    dirs.push(root);
    const hub = path.join(root, "hub.git");
    await execFile("schist", ["init", "--hub-path", hub, "--name", "drift", "--participant", "alpha"], { env: gitEnv() });
    const work = path.join(root, "work");
    await gitx(["clone", hub, work]);
    await gitx(["config", "user.email", "t@t"], { cwd: work });
    await gitx(["config", "user.name", "t"], { cwd: work });
    return { hub, work, root };
  }

  async function commitFiles(work: string, rels: string[], msg: string) {
    for (const rel of rels) {
      await fs.mkdir(path.dirname(path.join(work, rel)), { recursive: true });
      await fs.writeFile(path.join(work, rel), "# " + rel + "\n");
    }
    await gitx(["add", "."], { cwd: work });
    await gitx(["commit", "-m", msg], { cwd: work });
  }

  function push(work: string, identity: string | null) {
    const env = gitEnv({
      SSH_CONNECTION: undefined,
      SSH_CLIENT: undefined,
      SCHIST_IDENTITY_PINNED: undefined,
      GL_USER: undefined,
      SCHIST_IDENTITY: identity ?? undefined,
    });
    return pushMain(work, env, 90000);
  }

  test("out-of-scope write, unknown identity and missing identity are acl-rejected", async () => {
    const { work } = await realHub();
    await commitFiles(work, ["security/bad.md"], "out of scope");

    const outOfScope = await push(work, "alpha");
    expect(outOfScope.ok).toBe(false);
    expect(outOfScope.stderr).toMatch(/^remote: REJECTED: /m);
    expect(classifyPushFailure(outOfScope)).toBe("acl-rejected");

    const unknown = await push(work, "mallory");
    expect(unknown.stderr).toMatch(/^remote: REJECTED: unknown identity/m);
    expect(classifyPushFailure(unknown)).toBe("acl-rejected");

    const none = await push(work, null);
    expect(none.stderr).toMatch(/^remote: REJECTED: cannot determine push identity/m);
    expect(classifyPushFailure(none)).toBe("acl-rejected");
  }, 120000);

  test("a corrupt vault.yaml on the hub is acl-rejected on git's wrapper plus the REJECTED token", async () => {
    const { hub, work } = await realHub();
    // Replace the hub's served vault.yaml with one that does not parse, by
    // plumbing, as a hub admin editing the bare repo would.
    const git = (args: string[], input?: string) =>
      execFileSync("git", ["--git-dir", hub, ...args], {
        input,
        encoding: "utf-8",
        env: gitEnv({ GIT_AUTHOR_NAME: "t", GIT_AUTHOR_EMAIL: "t@t", GIT_COMMITTER_NAME: "t", GIT_COMMITTER_EMAIL: "t@t" }),
      }).trim();
    const blob = git(["hash-object", "-w", "--stdin"], "vault_version: [unclosed\n");
    const treeSha = git(["mktree"], "100644 blob " + blob + "\tvault.yaml\n");
    const commit = git(["commit-tree", treeSha, "-m", "corrupt"]);
    await gitx(["--git-dir", hub, "update-ref", "refs/heads/main", commit]);
    await gitx(["fetch", "origin"], { cwd: work });
    await gitx(["reset", "--hard", "origin/main"], { cwd: work });
    await commitFiles(work, ["notes/a.md"], "a note");

    const out = await push(work, "alpha");
    expect(out.ok).toBe(false);
    expect(out.stderr).toMatch(/failed to load vault\.yaml/);
    expect(classifyPushFailure(out)).toBe("acl-rejected");
  }, 120000);

  test("notes_per_sync: a push over the limit is rate-limited", async () => {
    const { work } = await realHub();
    await commitFiles(work, Array.from({ length: 25 }, (_, i) => "notes/n" + i + ".md"), "many notes");
    const out = await push(work, "alpha");
    expect(out.ok).toBe(false);
    expect(out.stderr).toMatch(/^remote: REJECTED: rate limit exceeded \(notes_per_sync:/m);
    expect(classifyPushFailure(out)).toBe("rate-limited");
  }, 120000);

  test("git_syncs_per_hour: the push past the sliding limit is rate-limited and names its window", async () => {
    const { work } = await realHub();
    let last: PushResult = { ok: true, code: 0, stdout: "", stderr: "" };
    for (let i = 0; i < 15 && last.ok; i++) {
      await commitFiles(work, ["notes/s" + i + ".md"], "sync " + i);
      last = await push(work, "alpha");
    }
    expect(last.ok).toBe(false);
    expect(last.stderr).toMatch(/^remote: REJECTED: rate limit exceeded \(git_syncs_per_hour:/m);
    expect(last.stderr).toMatch(/^remote: Retry after: \d+ seconds/m);
    expect(classifyPushFailure(last)).toBe("rate-limited");
  }, 180000);
});
