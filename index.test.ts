import assert from "node:assert/strict";
import test from "node:test";
import type {
  ExtensionAPI,
  ExtensionCommandContext,
  ExtensionContext,
} from "@earendil-works/pi-coding-agent";
import {
  createDictateExtension,
  MAX_FRAME_BYTES,
  MAX_TRANSCRIPT_BYTES,
  previewLines,
  PROTOCOL_VERSION,
  type DictateSocket,
} from "./index.ts";

type ShortcutHandler = (ctx: ExtensionContext) => Promise<void> | void;
type CommandHandler = (
  args: string,
  ctx: ExtensionCommandContext,
) => Promise<void> | void;
type EventHandler = (event: unknown, ctx: ExtensionContext) => Promise<void> | void;
type Frame = Record<string, unknown>;

class FakeSocket implements DictateSocket {
  readonly writes: string[] = [];
  endCount = 0;
  destroyCount = 0;
  private connectListener: (() => void) | undefined;
  private dataListener: ((chunk: Uint8Array) => void) | undefined;
  private errorListener: ((error: Error) => void) | undefined;
  private closeListener: (() => void) | undefined;

  onConnect(listener: () => void) {
    this.connectListener = listener;
  }
  onData(listener: (chunk: Uint8Array) => void) {
    this.dataListener = listener;
  }
  onError(listener: (error: Error) => void) {
    this.errorListener = listener;
  }
  onClose(listener: () => void) {
    this.closeListener = listener;
  }
  write(data: string) {
    this.writes.push(data);
  }
  end() {
    this.endCount++;
  }
  destroy() {
    this.destroyCount++;
  }
  connect() {
    this.connectListener?.();
  }
  data(data: string | Uint8Array) {
    this.dataListener?.(
      typeof data === "string" ? Buffer.from(data, "utf8") : data,
    );
  }
  frame(frame: Frame) {
    this.data(`${JSON.stringify(frame)}\n`);
  }
  error(message: string) {
    this.errorListener?.(new Error(message));
  }
  close() {
    this.closeListener?.();
  }
}

function createHarness() {
  const shortcuts = new Map<string, ShortcutHandler>();
  const commands = new Map<string, CommandHandler>();
  const events = new Map<string, EventHandler>();
  const sockets: FakeSocket[] = [];
  const socketPaths: string[] = [];
  const statuses: Array<string | undefined> = [];
  const notifications: Array<{ message: string; type?: string }> = [];
  const pasted: string[] = [];
  const widgets: Array<string[] | undefined> = [];
  const context = {
    ui: {
      theme: {
        fg: (_color: string, text: string) => text,
      },
      setStatus: (_key: string, text: string | undefined) => statuses.push(text),
      notify: (message: string, type?: string) =>
        notifications.push({ message, type }),
      pasteToEditor: (text: string) => pasted.push(text),
      setWidget: (_key: string, lines: string[] | undefined) => widgets.push(lines),
    },
  } as unknown as ExtensionContext;
  const api = {
    registerShortcut(key: string, options: { handler: ShortcutHandler }) {
      shortcuts.set(key, options.handler);
    },
    registerCommand(name: string, options: { handler: CommandHandler }) {
      commands.set(name, options.handler);
    },
    on(name: string, handler: EventHandler) {
      events.set(name, handler);
    },
  } as unknown as ExtensionAPI;

  createDictateExtension({
    socketPath: "/test/pi-dictate.sock",
    socketFactory: (path) => {
      socketPaths.push(path);
      const socket = new FakeSocket();
      sockets.push(socket);
      return socket;
    },
  })(api);

  const shortcut = (key: string) => {
    const handler = shortcuts.get(key);
    assert.ok(handler, `shortcut ${key} was registered`);
    return handler;
  };
  const command = (name: string) => {
    const handler = commands.get(name);
    assert.ok(handler, `command ${name} was registered`);
    return handler;
  };
  const event = (name: string) => {
    const handler = events.get(name);
    assert.ok(handler, `event ${name} was registered`);
    return handler;
  };
  const sentFrames = (socket: FakeSocket) =>
    socket.writes.map((line) => JSON.parse(line) as Frame);

  return {
    sockets,
    socketPaths,
    statuses,
    notifications,
    pasted,
    widgets,
    context,
    shortcut,
    command,
    event,
    sentFrames,
  };
}

type Harness = ReturnType<typeof createHarness>;

async function connectAndNegotiate(harness: Harness) {
  await harness.shortcut("alt+v")(harness.context);
  const socket = harness.sockets.at(-1);
  assert.ok(socket);
  socket.connect();
  const hello = harness.sentFrames(socket)[0];
  assert.equal(hello?.type, "hello");
  assert.equal(hello?.version, PROTOCOL_VERSION);
  assert.equal(typeof hello?.requestId, "string");
  assert.equal(harness.sentFrames(socket).length, 1, "start waits for hello");
  socket.frame({
    version: PROTOCOL_VERSION,
    type: "pong",
    requestId: hello?.requestId,
  });
  const start = harness.sentFrames(socket)[1];
  assert.equal(start?.type, "start");
  assert.equal(start?.version, PROTOCOL_VERSION);
  assert.equal(typeof start?.requestId, "string");
  assert.equal(typeof start?.generationId, "string");
  return { socket, generationId: start?.generationId as string };
}

function serviceFrame(
  socket: FakeSocket,
  generationId: string,
  type: string,
  fields: Frame = {},
) {
  socket.frame({
    version: PROTOCOL_VERSION,
    type,
    requestId: `event-${type}`,
    generationId,
    ...fields,
  });
}

test("status command negotiates a short read-only connection and reports backend diagnostics", async () => {
  const harness = createHarness();
  await harness.command("dictate-status")(
    "",
    harness.context as ExtensionCommandContext,
  );
  const socket = harness.sockets[0];
  assert.ok(socket);
  socket.connect();
  const hello = harness.sentFrames(socket)[0];
  assert.equal(hello?.type, "hello");
  socket.frame({
    version: PROTOCOL_VERSION,
    type: "pong",
    requestId: hello?.requestId,
    backend: "openai",
    model: "gpt-live-transcribe",
  });
  const ping = harness.sentFrames(socket)[1];
  assert.equal(ping?.type, "ping");
  socket.frame({
    version: PROTOCOL_VERSION,
    type: "pong",
    requestId: ping?.requestId,
  });

  assert.equal(harness.notifications.length, 1);
  assert.equal(harness.notifications[0]?.type, "info");
  assert.ok(harness.notifications[0]?.message.includes("openai"));
  assert.ok(harness.notifications[0]?.message.includes("gpt-live-transcribe"));
  assert.equal(socket.endCount, 1);
});

test("status diagnostics reject control characters without exposing them", async () => {
  const harness = createHarness();
  await harness.command("dictate-status")(
    "",
    harness.context as ExtensionCommandContext,
  );
  const socket = harness.sockets[0];
  assert.ok(socket);
  socket.connect();
  const hello = harness.sentFrames(socket)[0];
  socket.frame({
    version: PROTOCOL_VERSION,
    type: "pong",
    requestId: hello?.requestId,
    backend: "openai\nsecret",
  });

  assert.equal(harness.notifications.length, 1);
  assert.equal(harness.notifications[0]?.type, "error");
  assert.ok(!harness.notifications[0]?.message.includes("openai\nsecret"));
  assert.equal(socket.destroyCount, 1);
});

test("connection errors return to idle and the next start uses a fresh socket", async () => {
  const harness = createHarness();
  await harness.shortcut("alt+v")(harness.context);
  harness.sockets[0]?.error("socket unavailable");

  assert.equal(harness.notifications[0]?.type, "error");
  assert.equal(harness.statuses.at(-1), undefined);
  assert.equal(harness.sockets[0]?.destroyCount, 1);

  await harness.shortcut("alt+v")(harness.context);
  assert.equal(harness.sockets.length, 2);
  assert.deepEqual(harness.socketPaths, ["/test/pi-dictate.sock", "/test/pi-dictate.sock"]);
});

test("rejects a mismatched protocol version before sending start", async () => {
  const harness = createHarness();
  await harness.shortcut("alt+v")(harness.context);
  const socket = harness.sockets[0];
  assert.ok(socket);
  socket.connect();
  const hello = harness.sentFrames(socket)[0];
  socket.frame({
    version: PROTOCOL_VERSION + 1,
    type: "pong",
    requestId: hello?.requestId,
  });

  assert.equal(harness.sentFrames(socket).length, 1);
  assert.equal(socket.destroyCount, 1);
});

test("rejects a hello response with the wrong request ID", async () => {
  const harness = createHarness();
  await harness.shortcut("alt+v")(harness.context);
  const socket = harness.sockets[0];
  assert.ok(socket);
  socket.connect();
  socket.frame({
    version: PROTOCOL_VERSION,
    type: "pong",
    requestId: "not-the-hello-request",
  });

  assert.equal(harness.sentFrames(socket).length, 1);
  assert.equal(socket.destroyCount, 1);
});

test("rejects generation events before hello negotiation", async () => {
  const harness = createHarness();
  await harness.shortcut("alt+v")(harness.context);
  const socket = harness.sockets[0];
  assert.ok(socket);
  socket.connect();
  serviceFrame(socket, "generation-1", "state", { state: "listening" });

  assert.equal(socket.destroyCount, 1);
  assert.deepEqual(harness.pasted, []);
});

test("renders authoritative service states and sends a bounded stop command", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);

  serviceFrame(socket, generationId, "state", { state: "loading" });
  serviceFrame(socket, generationId, "state", { state: "listening" });
  await harness.shortcut("alt+v")(harness.context);
  const stop = harness.sentFrames(socket).at(-1);
  assert.equal(stop?.type, "stop");
  assert.equal(stop?.generationId, generationId);
  assert.ok(Buffer.byteLength(String(stop?.requestId)) <= 128);
  serviceFrame(socket, generationId, "state", { state: "stopping" });
  serviceFrame(socket, generationId, "state", { state: "transcribing" });

  assert.equal(harness.statuses.length, 4);
  assert.ok(harness.statuses.every((status) => status !== undefined));
});

test("scrolls bounded audio levels through the listening waveform", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);
  serviceFrame(socket, generationId, "state", { state: "listening" });
  serviceFrame(socket, generationId, "level", { level: 0.5 });
  serviceFrame(socket, generationId, "level", { level: 1 });

  assert.deepEqual(harness.statuses.map((status) => status?.match(/[▁▂▃▄▅▆▇█]+/u)?.[0]), [
    "▁▁▁▁▁▁▁▁▁▁▁▁",
    "▁▁▁▁▁▁▁▁▁▁▁▅",
    "▁▁▁▁▁▁▁▁▁▁▅█",
  ]);
});

test("rejects audio levels outside listening or the normalized range", async () => {
  const beforeListening = createHarness();
  const pending = await connectAndNegotiate(beforeListening);
  serviceFrame(pending.socket, pending.generationId, "level", { level: 0.5 });
  assert.equal(pending.socket.destroyCount, 1);
  assert.deepEqual(beforeListening.pasted, []);

  const outOfRange = createHarness();
  const active = await connectAndNegotiate(outOfRange);
  serviceFrame(active.socket, active.generationId, "state", { state: "listening" });
  serviceFrame(active.socket, active.generationId, "level", { level: 1.1 });
  assert.equal(active.socket.destroyCount, 1);
  assert.deepEqual(outOfRange.pasted, []);
});

test("ignores stale generations but rejects malformed and oversized frames", async () => {
  const staleHarness = createHarness();
  const { socket: staleSocket, generationId } = await connectAndNegotiate(staleHarness);
  serviceFrame(staleSocket, "old-generation", "state", { state: "listening" });
  assert.deepEqual(staleHarness.statuses, []);
  serviceFrame(staleSocket, generationId, "state", { state: "listening" });
  assert.equal(staleHarness.statuses.length, 1);
  assert.notEqual(staleHarness.statuses[0], undefined);

  const malformedHarness = createHarness();
  const malformed = await connectAndNegotiate(malformedHarness);
  malformed.socket.data("{not json}\n");
  assert.equal(malformed.socket.destroyCount, 1);

  const nonObjectHarness = createHarness();
  const nonObject = await connectAndNegotiate(nonObjectHarness);
  nonObject.socket.data("null\n");
  assert.equal(nonObject.socket.destroyCount, 1);

  const oversizedHarness = createHarness();
  const oversized = await connectAndNegotiate(oversizedHarness);
  oversized.socket.data("x".repeat(MAX_FRAME_BYTES + 1));
  assert.equal(oversized.socket.destroyCount, 1);
});

test("rejects invalid UTF-8 instead of altering transcript text", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);
  serviceFrame(socket, generationId, "state", { state: "listening" });
  await harness.shortcut("alt+v")(harness.context);
  serviceFrame(socket, generationId, "state", { state: "transcribing" });
  const prefix = Buffer.from(
    JSON.stringify({
      version: PROTOCOL_VERSION,
      type: "result",
      requestId: "event-result",
      generationId,
      transcript: "",
    }).replace('"transcript":""}', '"transcript":"'),
  );
  const suffix = Buffer.from('"}\n');
  socket.data(Buffer.concat([prefix, Buffer.from([0xc3, 0x28]), suffix]));

  assert.equal(socket.destroyCount, 1);
  assert.deepEqual(harness.pasted, []);
});

test("service idle closes the accepted connection and forces a fresh handshake", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);
  serviceFrame(socket, generationId, "state", { state: "loading" });
  serviceFrame(socket, generationId, "state", { state: "idle" });
  assert.equal(socket.endCount, 1);
  assert.equal(harness.statuses.at(-1), undefined);

  await harness.shortcut("alt+v")(harness.context);
  assert.equal(harness.sockets.length, 2);
  harness.sockets[1]?.connect();
  assert.equal(harness.sentFrames(harness.sockets[1] as FakeSocket)[0]?.type, "hello");
});

test("an empty result leaves the editor unchanged and reports no speech", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);
  serviceFrame(socket, generationId, "state", { state: "listening" });
  await harness.shortcut("alt+v")(harness.context);
  serviceFrame(socket, generationId, "state", { state: "transcribing" });
  serviceFrame(socket, generationId, "result", { transcript: "  " });

  assert.deepEqual(harness.pasted, []);
  assert.equal(harness.notifications.length, 1);
  assert.equal(harness.notifications[0]?.type, "info");
  assert.equal(socket.endCount, 1);
});

test("pastes exactly one non-empty current result through the public editor API", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);
  serviceFrame(socket, generationId, "state", { state: "listening" });
  await harness.shortcut("alt+v")(harness.context);
  serviceFrame(socket, generationId, "state", { state: "stopping" });
  serviceFrame(socket, generationId, "state", { state: "transcribing" });
  serviceFrame(socket, generationId, "result", { transcript: "typed words" });
  serviceFrame(socket, generationId, "result", { transcript: "duplicate" });

  assert.deepEqual(harness.pasted, ["typed words"]);
  assert.equal(harness.statuses.at(-1), undefined);

  const oversizedTranscriptHarness = createHarness();
  const active = await connectAndNegotiate(oversizedTranscriptHarness);
  serviceFrame(active.socket, active.generationId, "state", { state: "listening" });
  await oversizedTranscriptHarness.shortcut("alt+v")(oversizedTranscriptHarness.context);
  serviceFrame(active.socket, active.generationId, "state", { state: "transcribing" });
  serviceFrame(active.socket, active.generationId, "result", {
    transcript: "t".repeat(MAX_TRANSCRIPT_BYTES + 1),
  });
  assert.deepEqual(oversizedTranscriptHarness.pasted, []);
  assert.equal(active.socket.destroyCount, 1);
});

test("disconnects and service errors return safely to idle without delivery", async () => {
  const disconnected = createHarness();
  const first = await connectAndNegotiate(disconnected);
  first.socket.close();
  assert.deepEqual(disconnected.pasted, []);
  await disconnected.shortcut("alt+v")(disconnected.context);
  assert.equal(disconnected.sockets.length, 2);

  const failed = createHarness();
  const second = await connectAndNegotiate(failed);
  serviceFrame(second.socket, second.generationId, "error", {
    code: "model_failed",
    detail: "model unavailable",
  });
  assert.equal(second.socket.destroyCount, 1);
  assert.deepEqual(failed.pasted, []);
});

test("cancellation during loading tombstones later events and the slash command also cancels", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);
  serviceFrame(socket, generationId, "state", { state: "loading" });
  await harness.shortcut("alt+n")(harness.context);

  assert.equal(harness.sentFrames(socket).at(-1)?.type, "cancel");
  assert.equal(socket.endCount, 1);
  serviceFrame(socket, generationId, "state", { state: "listening" });
  serviceFrame(socket, generationId, "result", { transcript: "must not appear" });
  assert.deepEqual(harness.pasted, []);
  assert.equal(harness.statuses.at(-1), undefined);

  const next = await connectAndNegotiate(harness);
  serviceFrame(next.socket, next.generationId, "state", { state: "listening" });
  await harness.command("dictate-cancel")(
    "",
    harness.context as ExtensionCommandContext,
  );
  assert.equal(harness.sentFrames(next.socket).at(-1)?.type, "cancel");
  assert.equal(next.socket.endCount, 1);
});

test("shutdown best-effort cancels, closes, clears status, and remains delivery-neutral", async () => {
  const harness = createHarness();
  const { socket, generationId } = await connectAndNegotiate(harness);
  serviceFrame(socket, generationId, "state", { state: "listening" });
  const shutdown = harness.event("session_shutdown");
  await shutdown({}, harness.context);
  await shutdown({}, harness.context);

  assert.equal(harness.sentFrames(socket).at(-1)?.type, "cancel");
  assert.equal(socket.endCount, 1);
  assert.equal(harness.statuses.at(-1), undefined);
  serviceFrame(socket, generationId, "result", { transcript: "never paste cleanup" });
  assert.deepEqual(harness.pasted, []);
});

test("asks for live text only from a service that offers it, and clears it with the result", async () => {
  const harness = createHarness();
  await harness.shortcut("alt+v")(harness.context);
  const socket = harness.sockets[0];
  assert.ok(socket);
  socket.connect();
  socket.frame({
    version: PROTOCOL_VERSION,
    type: "pong",
    requestId: harness.sentFrames(socket)[0]?.requestId,
    realtime: true,
  });
  const start = harness.sentFrames(socket)[1];
  assert.equal(start?.partials, true);
  const generationId = start?.generationId as string;

  serviceFrame(socket, generationId, "state", { state: "listening" });
  serviceFrame(socket, generationId, "partial", { text: "hello\u001b[2J there" });
  assert.deepEqual(harness.widgets, [["hello [2J there"]]);
  assert.deepEqual(harness.pasted, [], "live text never reaches the draft");

  await harness.shortcut("alt+v")(harness.context);
  serviceFrame(socket, generationId, "state", { state: "stopping" });
  serviceFrame(socket, generationId, "state", { state: "transcribing" });
  serviceFrame(socket, generationId, "result", { transcript: "hello there" });
  assert.equal(harness.widgets.at(-1), undefined);
  assert.deepEqual(harness.pasted, ["hello there"]);
});

test("a service without live text gets the plain start request", async () => {
  const harness = createHarness();
  const { socket } = await connectAndNegotiate(harness);
  assert.equal("partials" in (harness.sentFrames(socket)[1] ?? {}), false);
});

test("live text keeps only its last lines, including text without spaces", () => {
  const lines = previewLines(`${"word ".repeat(100)}end`);
  assert.equal(lines.length, 3);
  assert.ok(lines.every((line) => line.length <= 76));
  assert.ok(lines.at(-1)?.endsWith("end"));
  assert.equal(previewLines("字".repeat(500)).length, 3);
});

async function chooseLanguage(harness: Harness, argument: string) {
  await harness.command("dictate-language")(argument, harness.context as ExtensionCommandContext);
  const socket = harness.sockets.at(-1);
  assert.ok(socket);
  socket.connect();
  for (const index of [0, 1]) {
    socket.frame({
      version: PROTOCOL_VERSION,
      type: "pong",
      requestId: harness.sentFrames(socket)[index]?.requestId,
      backend: "local",
      model: "tinyasr",
      language: "en",
      languages: ["en", "fr", "zh-Hans"],
    });
  }
}

async function startFrame(harness: Harness) {
  await harness.shortcut("alt+v")(harness.context);
  const socket = harness.sockets.at(-1);
  assert.ok(socket);
  socket.connect();
  socket.frame({
    version: PROTOCOL_VERSION,
    type: "pong",
    requestId: harness.sentFrames(socket)[0]?.requestId,
    languages: ["en", "fr", "zh-Hans"],
  });
  return harness.sentFrames(socket)[1];
}

test("a chosen language goes with each recording until it is reset to the default", async () => {
  const harness = createHarness();
  await chooseLanguage(harness, "FR");
  assert.match(harness.notifications.at(-1)?.message ?? "", /this session: fr/);
  assert.equal((await startFrame(harness))?.language, "fr");

  await harness.shortcut("alt+n")(harness.context);
  await chooseLanguage(harness, "default");
  assert.equal("language" in ((await startFrame(harness)) ?? {}), false);
});

test("a language that is not installed is refused with the host command to add it", async () => {
  const harness = createHarness();
  await chooseLanguage(harness, "de");
  assert.equal(harness.notifications.at(-1)?.type, "error");
  assert.match(harness.notifications.at(-1)?.message ?? "", /install\.sh language add de/);
  assert.equal("language" in ((await startFrame(harness)) ?? {}), false);
});

test("without an argument the language command lists what is installed", async () => {
  const harness = createHarness();
  await chooseLanguage(harness, "");
  assert.match(harness.notifications.at(-1)?.message ?? "", /Installed: en, fr, zh-Hans/);
});
