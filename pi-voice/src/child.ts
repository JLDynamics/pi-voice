import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { createWriteStream, existsSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { ChildPid, ShortResult, UserText, VoiceEvent, WorkId } from "./voice-core.ts";

export type VoiceLease = {
  ownerPid: number;
  voicePid: number;
  executable: string;
};

export type HeadlessIn =
  | { type: "quit" }
  | { type: "mute"; muted: boolean }
  | { type: "interrupt" }
  | { type: "user"; text: string }
  | { type: "result"; id: string; speak: string; full: string }
  | { type: "job_update"; id: string; status: JobUpdateStatus; note?: string }
  | { type: "progress"; id: string; tool: string; phase: ProgressPhase; summary: string; active: string }
  | { type: "snapshot"; id: string; payload: string };

/** Job phases the extension reports to Voice (`contracts/pi-voice.json` `jobStatuses`). */
export const JOB_UPDATE_STATUSES = ["queued", "working", "done", "stopped", "superseded", "dropped", "failed"] as const;
export type JobUpdateStatus = (typeof JOB_UPDATE_STATUSES)[number];

/**
 * One tool transition, Codex's item shape reduced to what a spoken status line
 * needs: which tool, whether it started or ended, a short argument summary, and
 * every tool still running so Voice can render "+N more".
 */
export const PROGRESS_PHASES = ["start", "update", "end", "error"] as const;
export type ProgressPhase = (typeof PROGRESS_PHASES)[number];

/**
 * How hard Pi should think on one job, picked by the voice model per handoff
 * (Codex's `backend_thinking_effort`). `off` is the fast default; pi's only
 * hook is the session-wide thinking level, so the extension applies it when the
 * job's turn starts and restores the previous level when the job ends.
 */
export const THINKING_EFFORTS = ["off", "minimal", "low", "medium", "high"] as const;
export type ThinkingEffort = (typeof THINKING_EFFORTS)[number];
export const DEFAULT_EFFORT: ThinkingEffort = "off";

/** Narrow an untrusted string (a wire field, a model argument) to an effort. */
export function asEffort(value: unknown): ThinkingEffort {
  return typeof value === "string" && (THINKING_EFFORTS as readonly string[]).includes(value)
    ? (value as ThinkingEffort)
    : DEFAULT_EFFORT;
}

/**
 * Every stdio message the extension sends Voice. Field names live only here,
 * so `contract.test.ts` checks them against `contracts/pi-voice.json`.
 */
export const toVoice = {
  quit: (): HeadlessIn => ({ type: "quit" }),
  mute: (muted: boolean): HeadlessIn => ({ type: "mute", muted }),
  interrupt: (): HeadlessIn => ({ type: "interrupt" }),
  user: (text: string): HeadlessIn => ({ type: "user", text }),
  result: (id: string, speak: string, full: string): HeadlessIn => ({ type: "result", id, speak, full }),
  jobUpdate: (id: string, status: JobUpdateStatus, note?: string): HeadlessIn =>
    note ? { type: "job_update", id, status, note } : { type: "job_update", id, status },
  progress: (id: string, tool: string, phase: ProgressPhase, summary: string, active: string): HeadlessIn =>
    ({ type: "progress", id, tool, phase, summary, active }),
  snapshot: (id: string, payload: string): HeadlessIn => ({ type: "snapshot", id, payload }),
};

const REPO_ROOT = join(dirname(fileURLToPath(import.meta.url)), "../..");

export function openVoiceTool(name: "Pi Voice Setup" | "Pi Conversation Recorder"): void {
  const setup = join(REPO_ROOT, "pi-voice/build", name + ".app");
  if (!existsSync(setup)) throw new Error(`Run bash macos/Voice/scripts/build.sh to build ${name}.`);
  execFileSync("/usr/bin/open", [setup], { timeout: 5000, stdio: "ignore" });
}

export function voiceBin(): string {
  return (
    process.env.VOICE_BIN ||
    join(REPO_ROOT, "macos/Voice/build/Voice.app/Contents/MacOS/Voice")
  );
}

export function leasePath(): string {
  return join(process.env.TMPDIR || tmpdir(), "pi-voice.lease.json");
}

export function stderrLogPath(pid: ChildPid): string {
  return join(process.env.TMPDIR || tmpdir(), `pi-voice.${pid}.stderr.log`);
}

export function headlessChildEnv(base: NodeJS.ProcessEnv = process.env, history: VoiceHistoryTurn[] = []): NodeJS.ProcessEnv {
  const env = { ...base, VOICE_THINKER: "luna", VOICE_HISTORY: JSON.stringify(history) };
  return env;
}

export type VoiceHistoryTurn = { role: "user" | "assistant"; text: string };

export class VoiceChild {
  readonly pid: ChildPid;
  private readonly proc: ChildProcess;
  /** Voice's stderr log; the extension adds its own job lines here (see `note`). */
  private log?: NodeJS.WritableStream;

  private constructor(pid: ChildPid, proc: ChildProcess) {
    this.pid = pid;
    this.proc = proc;
  }

  static spawn(onEvent: (event: VoiceEvent) => void, history: VoiceHistoryTurn[] = []): VoiceChild {
    const bin = voiceBin();
    if (!existsSync(bin)) {
      throw new Error(`Voice binary missing. Build it with ${join(REPO_ROOT, "macos/Voice/scripts/build.sh")}`);
    }
    const proc = spawn(bin, ["--headless"], {
      stdio: ["pipe", "pipe", "pipe"],
      env: headlessChildEnv(process.env, history),
    });
    if (proc.pid == null) throw new Error("Voice spawn returned no pid");
    const pid = proc.pid as ChildPid;
    const child = new VoiceChild(pid, proc);
    writeLease({ ownerPid: process.pid, voicePid: proc.pid, executable: bin });
    const log = createWriteStream(stderrLogPath(pid), { flags: "a" });
    proc.stderr?.pipe(log);
    child.log = log;
    let leftover = "";
    const ignoredReasons = new Set<string>();
    proc.stdout?.setEncoding("utf8");
    proc.stdout?.on("data", (chunk: string) => {
      leftover += chunk;
      let nl = leftover.indexOf("\n");
      while (nl >= 0) {
        const line = leftover.slice(0, nl);
        leftover = leftover.slice(nl + 1);
        const decoded = decodeLine(line);
        if (!("ignored" in decoded)) {
          if (decoded.tag === "work") child.note(`job ${decoded.id} work received`);
          else if (decoded.tag === "stopWork") child.note("stop_work received");
          onEvent(decoded);
        }
        else if (line.trim() && !ignoredReasons.has(decoded.ignored)) {
          // One line per distinct reason, next to Voice's own stderr.
          ignoredReasons.add(decoded.ignored);
          child.note(`ignored Voice stdout line: ${decoded.ignored}`);
        }
        nl = leftover.indexOf("\n");
      }
    });
    proc.on("error", (err) => onEvent({ tag: "error", message: err.message }));
    proc.on("exit", (code) => {
      log.end();
      clearOwnedLease();
      onEvent({ tag: "childExit", code });
    });
    return child;
  }

  setMuted(closed: boolean): void {
    this.send(toVoice.mute(closed));
  }

  interrupt(): void {
    this.send(toVoice.interrupt());
  }

  ingestUser(text: UserText): void {
    const trimmed = String(text).trim();
    if (!trimmed) return;
    this.send(toVoice.user(trimmed));
  }

  postResult(id: WorkId, speak: ShortResult, full: string): void {
    this.note(`job ${id} result sent (${full.length} chars)`);
    this.send(toVoice.result(id, speak, full));
  }

  sendJobUpdate(id: WorkId, status: JobUpdateStatus, note?: string): void {
    this.note(`job ${id} ${status}${note ? `: ${note.slice(0, 120)}` : ""}`);
    this.send(toVoice.jobUpdate(id, status, note));
  }

  /** One structured tool transition. Cheap: no JSON of results, no arguments. */
  sendProgress(id: WorkId, tool: string, phase: ProgressPhase, summary: string, active: string): void {
    this.note(`job ${id} ${tool} ${phase}${summary ? ` (${summary})` : ""}${active ? ` active=${active}` : ""}`);
    this.send(toVoice.progress(id, tool, phase, summary, active));
  }

  /** Answer a `check_thinking` call: the job's live state, serialized. */
  sendSnapshot(id: WorkId | "", payload: unknown): void {
    const text = JSON.stringify(payload);
    this.note(`snapshot ${id || "(current)"} ${text.length} chars`);
    this.send(toVoice.snapshot(id, text));
  }

  quit(): void {
    this.send(toVoice.quit());
    const proc = this.proc;
    setTimeout(() => {
      if (proc.exitCode == null && proc.signalCode == null) proc.kill("SIGTERM");
    }, 2000).unref?.();
    setTimeout(() => {
      if (proc.exitCode == null && proc.signalCode == null) proc.kill("SIGKILL");
    }, 4000).unref?.();
  }

  kill(): void {
    try {
      this.proc.kill("SIGKILL");
    } catch {
      // already gone
    }
  }

  /**
   * One extension line in Voice's stderr log, so a job id is traceable across
   * this log, Voice's own `[PiJob]` lines, and the `pi-voice.jobs.jsonl` journal.
   */
  note(line: string): void {
    this.log?.write(`${new Date().toISOString()} [pi-voice] ${line}\n`);
  }

  private send(msg: HeadlessIn): void {
    const stdin = this.proc.stdin;
    if (!stdin || stdin.destroyed) return;
    stdin.write(`${JSON.stringify(msg)}\n`);
  }
}

/** Why a stdout line from Voice was not turned into an event. */
export type IgnoredLine = { ignored: string };

/** One stdout line from Voice, never throws. Checked against `contracts/pi-voice.json` `stdio.fromVoice`. */
export function parseLine(raw: string): VoiceEvent | undefined {
  const decoded = decodeLine(raw);
  return "ignored" in decoded ? undefined : decoded;
}

/** Like `parseLine`, but says why a line was dropped, for the stderr log. */
export function decodeLine(raw: string): VoiceEvent | IgnoredLine {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { ignored: "not JSON" };
  }
  if (parsed == null || typeof parsed !== "object" || Array.isArray(parsed)) return { ignored: "not a JSON object" };
  const object = parsed as { type?: unknown; message?: unknown; text?: unknown; id?: unknown; brief?: unknown; item_id?: unknown; request?: unknown; effort?: unknown };
  if (object.type === "ready") return { tag: "ready" };
  if (object.type === "request_error") return { tag: "requestError", message:
    typeof object.message === "string" && object.message ? object.message : "Reply failed" };
  if (object.type === "error") {
    return {
      tag: "error",
      message: typeof object.message === "string" && object.message ? object.message : "Voice failed",
    };
  }
  if (object.type === "speech_started") return { tag: "speechStarted" };
  if (object.type === "heard") {
    const text = typeof object.text === "string" ? object.text.trim() : "";
    if (!text) return { ignored: "heard: empty text" };
    // The server item id is stable across the revisions of one utterance, and
    // is the only reliable way to tell "the same sentence again, re-transcribed"
    // from "a new sentence". The text itself cannot: STT rewrites words it
    // already returned, so a later revision is often not an extension of the
    // earlier one ("that's good. Yeah, it's just uh" -> "that's good, you know,
    // yeah. Okay, so").
    const itemId = typeof object.item_id === "string" ? object.item_id : "";
    return { tag: "heard", text: text as UserText, itemId };
  }
  if (object.type === "spoken") {
    const text = typeof object.text === "string" ? object.text.trim() : "";
    if (!text) return { ignored: "spoken: empty text" };
    return { tag: "spoken", text, itemId: typeof object.item_id === "string" ? object.item_id : "" };
  }
  if (object.type === "spoken_delta") {
    const text = typeof object.text === "string" ? object.text : "";
    if (!text) return { ignored: "spoken_delta: empty text" };
    return { tag: "spokenDelta", text, itemId: typeof object.item_id === "string" ? object.item_id : "" };
  }
  if (object.type === "stop_work") return { tag: "stopWork" };
  if (object.type === "status") {
    const id = typeof object.id === "string" ? object.id.trim() : "";
    const request = typeof object.request === "string" ? object.request : "";
    return { tag: "statusRequest", id: id as WorkId | "", request };
  }
  if (object.type === "work") {
    const id = typeof object.id === "string" ? object.id.trim() : "";
    const brief = typeof object.brief === "string" ? object.brief.trim() : "";
    if (!id || !brief) return { ignored: "work: missing id or brief" };
    // An older Voice build sends no effort; the fast default is the safe read.
    return { tag: "work", id: id as WorkId, brief: brief as UserText, effort: asEffort(object.effort) };
  }
  return { ignored: `unknown type ${typeof object.type === "string" ? object.type : "(none)"}` };
}

export function liveForeignOwner(): string | undefined {
  const lease = readLease();
  if (!lease) return;
  if (lease.ownerPid !== process.pid && pidAlive(lease.ownerPid)) {
    return "Voice is already running in another Pi window";
  }
}

export async function reapOrphans(): Promise<string | undefined> {
  const blocked = liveForeignOwner();
  if (blocked) return blocked;
  const lease = readLease();
  if (!lease) return;
  if (pidAlive(lease.voicePid) && isHeadlessVoice(lease.voicePid, lease.executable)) {
    killPid(lease.voicePid, "SIGTERM");
    await sleep(200);
    if (pidAlive(lease.voicePid)) killPid(lease.voicePid, "SIGKILL");
  }
  clearLease();
}

export function clearOwnedLease(): void {
  const lease = readLease();
  if (!lease || lease.ownerPid === process.pid) clearLease();
}

function isHeadlessVoice(pid: number, executable: string): boolean {
  const args = processArgs(pid);
  if (!args) return false;
  if (!args.includes("--headless")) return false;
  const exe = executable.trim();
  if (!exe) return false;
  return args.includes(exe) || args.includes(basename(exe));
}

function processArgs(pid: number): string | undefined {
  try {
    const out = execFileSync("ps", ["-p", String(pid), "-ww", "-o", "args="], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    return out || undefined;
  } catch {
    return;
  }
}

function pidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === "EPERM";
  }
}

function killPid(pid: number, signal: NodeJS.Signals): void {
  try {
    process.kill(pid, signal);
  } catch {
    // already gone
  }
}

function readLease(): VoiceLease | undefined {
  try {
    const parsed = JSON.parse(readFileSync(leasePath(), "utf8")) as Partial<VoiceLease>;
    if (
      typeof parsed.ownerPid === "number" &&
      typeof parsed.voicePid === "number" &&
      typeof parsed.executable === "string"
    ) {
      return { ownerPid: parsed.ownerPid, voicePid: parsed.voicePid, executable: parsed.executable };
    }
  } catch {
    return;
  }
}

function writeLease(lease: VoiceLease): void {
  writeFileSync(leasePath(), `${JSON.stringify(lease)}\n`);
}

function clearLease(): void {
  try {
    unlinkSync(leasePath());
  } catch {
    // missing is the desired end state
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
