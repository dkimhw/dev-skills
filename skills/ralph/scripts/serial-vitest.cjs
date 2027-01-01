// Preloaded only in the builder's Node processes. Ralph runs the full checks separately.
const { basename } = require("node:path");
const { isMainThread } = require("node:worker_threads");

if (isMainThread && /^vitest(?:\.mjs)?$/.test(basename(process.argv[1] || ""))) {
  const args = process.argv.slice(2);
  function stop(reason) {
    console.error("Ralph: " + reason + " Ralph runs the full suite after the builder finishes.");
    process.exit(1);
  }
  if (args.some(arg => /^--shard(?:=|$)/.test(arg))) stop("Do not shard tests.");
  if (!args.some(arg => !arg.startsWith("-") && /\.(test|spec)\.[cm]?[jt]sx?$/.test(arg))) {
    stop("Pass a targeted test file to vitest run.");
  }
  const workers = args.filter(arg => /^--max-?workers(?:=|$)/i.test(arg));
  if (workers.length !== 1 || workers[0] !== "--maxWorkers=1") stop("Use --maxWorkers=1.");

  // Hold a lock on the worktree directory across packages. The kernel releases it on exit,
  // even when a test process is killed. Each Vitest invocation has its own worker pool.
  const fd = require("node:fs").openSync(process.env.DEV_RALPH_WORKTREE, "r");
  const lock = require("node:child_process").spawnSync("flock", ["-n", "3"], {
    stdio: ["ignore", "ignore", "inherit", fd],
  });
  if (lock.error || lock.status !== 0) {
    stop(lock.status === 1 ? "A test is already running. Wait for it to finish." : "Cannot lock the worktree with flock.");
  }
}
