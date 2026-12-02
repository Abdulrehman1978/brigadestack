import { execFile } from "node:child_process";
import { lstat } from "node:fs/promises";
import { isAbsolute, join } from "node:path";
import { promisify } from "node:util";

const run = promisify(execFile);
const briefName = "BRIGADE-BRIEF.md";
const routingMarkers = new Set(["agent", "channel", "cron", "direct", "dm", "group", "subagent", "unknown"]);

function isDirectSession(sessionKey, mainKey) {
  if (typeof sessionKey !== "string") return false;
  const [scope, agent, ...route] = sessionKey.split(":");
  if (scope !== "agent" || !/^[a-z0-9_-]+$/.test(agent ?? "")) return false;
  if (route.join(":") === mainKey?.trim().toLowerCase()) return false;

  // Accept the canonical per-peer, per-channel-peer and per-account-channel-peer shapes.
  const peer = route.pop();
  const kind = route.pop();
  return kind === "direct" && /^[a-zA-Z0-9+_.@-]+$/.test(peer ?? "") &&
    route.length <= 2 && route.every((part) => /^[a-z0-9_-]+$/.test(part) && !routingMarkers.has(part));
}

async function readBrief(workspaceDir, deadlineAt) {
  const brigadeDir = join(workspaceDir, ".brigade");
  if (!(await lstat(brigadeDir)).isDirectory()) return "";
  const config = await lstat(join(brigadeDir, "config.json"));
  const remainingMs = Math.floor(deadlineAt - performance.now());
  if (!config.isFile() || remainingMs <= 0) return "";

  const { stdout } = await run("brigade", ["work", "brief", "--target", workspaceDir], {
    timeout: remainingMs,
    killSignal: "SIGKILL",
    maxBuffer: 64 * 1024,
    env: {
      ...process.env,
      BRIGADE_WORK_BRIEF_SECTION_TIMEOUT: "0.75",
      BRIGADE_WORK_BRIEF_BUDGET: "3",
    },
  });
  return stdout.split(/\r?\n/, 40).join("\n").trimEnd();
}

export default async function brigadeBrief(event) {
  if (event.type !== "agent" || event.action !== "bootstrap") return;

  const { workspaceDir, bootstrapFiles, sessionKey, cfg } = event.context ?? {};
  if (typeof workspaceDir !== "string" || !isAbsolute(workspaceDir) || !Array.isArray(bootstrapFiles)) return;
  if (!isDirectSession(sessionKey, cfg?.session?.mainKey)) return;

  // OpenClaw strips root memory for shared runs even if the session key looks direct.
  const rootMemory = join(workspaceDir, "MEMORY.md");
  if (!bootstrapFiles.some((file) => file?.name === "MEMORY.md" && file.path === rootMemory &&
    file.missing === false)) return;

  const path = join(workspaceDir, briefName);
  const hasBrief = () => bootstrapFiles.some((file) => file?.path === path);
  if (hasBrief()) return;

  const timeoutMs = 5_000;
  const deadlineAt = performance.now() + timeoutMs;
  let timer;
  const deadline = new Promise((resolve) => {
    timer = setTimeout(() => resolve(""), timeoutMs);
  });

  try {
    const content = await Promise.race([readBrief(workspaceDir, deadlineAt), deadline]);
    if (content && !hasBrief()) {
      bootstrapFiles.push({ name: briefName, path, content, missing: false });
    }
  } catch {
    // Missing inputs and failed commands leave the bootstrap context untouched.
  } finally {
    clearTimeout(timer);
  }
}
