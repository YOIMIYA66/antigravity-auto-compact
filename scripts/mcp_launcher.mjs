#!/usr/bin/env node
import { spawn, spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const scriptPath = path.join(scriptDir, "settings_mcp.py");

const candidates = [];
let envPython = (process.env.AUTO_COMPACT_PYTHON || "").trim();
if (
  envPython.length >= 2 &&
  ((envPython.startsWith('"') && envPython.endsWith('"')) ||
    (envPython.startsWith("'") && envPython.endsWith("'")))
) {
  envPython = envPython.slice(1, -1).trim();
}
if (envPython) {
  candidates.push({ cmd: envPython, prefix: [] });
}
if (process.platform === "win32") {
  candidates.push({ cmd: "py", prefix: ["-3"] });
  candidates.push({ cmd: "python", prefix: [] });
  candidates.push({ cmd: "python3", prefix: [] });
} else if (process.platform === "darwin") {
  candidates.push({ cmd: "/opt/homebrew/bin/python3", prefix: [] });
  candidates.push({ cmd: "/usr/local/bin/python3", prefix: [] });
  candidates.push({ cmd: "python3", prefix: [] });
  candidates.push({ cmd: "/usr/bin/python3", prefix: [] });
  candidates.push({ cmd: "python", prefix: [] });
} else {
  candidates.push({ cmd: "python3", prefix: [] });
  candidates.push({ cmd: "python", prefix: [] });
}

function works(candidate) {
  try {
    const res = spawnSync(
      candidate.cmd,
      [
        ...candidate.prefix,
        "-c",
        "import sys; print(1 if sys.version_info >= (3, 9) else 0)",
      ],
      { encoding: "utf8", timeout: 4000, windowsHide: true }
    );
    return !res.error && res.status === 0 && String(res.stdout || "").trim() === "1";
  } catch {
    return false;
  }
}

const chosen = candidates.find(works);
if (!chosen) {
  const tried = candidates.map((c) => [c.cmd, ...c.prefix].join(" ")).join(", ");
  process.stderr.write(
    `[auto-compact] No working Python >= 3.9 interpreter found. Tried: ${tried}. Install Python 3.9+ or set AUTO_COMPACT_PYTHON.\n`
  );
  process.exit(1);
}

const childEnv = {
  ...process.env,
  PYTHONUTF8: "1",
  PYTHONIOENCODING: "utf-8",
};

const child = spawn(chosen.cmd, [...chosen.prefix, "-u", scriptPath], {
  stdio: "inherit",
  windowsHide: true,
  env: childEnv,
});

let forwardedSignal = null;
for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, () => {
    forwardedSignal = sig;
    try {
      child.kill(sig);
    } catch {
      // child already gone
    }
  });
}

child.on("error", (err) => {
  process.stderr.write(`[auto-compact] Failed to start Python 3: ${err.message}\n`);
  process.exit(1);
});

child.on("exit", (code, signal) => {
  if (typeof code === "number") {
    process.exit(code);
  }
  if (signal && forwardSignalMatches(signal)) {
    process.exit(0);
  }
  process.exit(1);
});

function forwardSignalMatches(signal) {
  return forwardedSignal !== null && signal === forwardedSignal;
}
