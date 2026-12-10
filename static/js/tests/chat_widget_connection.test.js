const test = require("node:test");
const assert = require("node:assert/strict");

global.WorldChatWidgetCore = require("../chat_widget_core.js");
global.WebSocketReconnectPolicy = require("../websocket_reconnect.js");
const SERVICE_UNAVAILABLE_CLOSE_CODE = global.WebSocketReconnectPolicy.CLOSE_CODES.SERVICE_UNAVAILABLE;
const chatWidgetConnection = require("../chat_widget_connection.js");

class FakeWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.CONNECTING;
    this.sent = [];
    FakeWebSocket.instances.push(this);
  }

  send(payload) {
    this.sent.push(payload);
  }

  close() {
    this.readyState = FakeWebSocket.CLOSED;
    if (typeof this.onclose === "function") {
      this.onclose();
    }
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    if (typeof this.onopen === "function") {
      this.onopen();
    }
  }

  emitClose(code) {
    this.readyState = FakeWebSocket.CLOSED;
    if (typeof this.onclose === "function") {
      this.onclose({ code });
    }
  }

  emitMessage(payload) {
    if (typeof this.onmessage === "function") {
      this.onmessage({ data: JSON.stringify(payload) });
    }
  }
}

test("connection controller sends payloads after socket opens", () => {
  FakeWebSocket.instances = [];
  const statuses = [];
  const rendererCalls = [];
  let pingCallback = null;

  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: {
      appendSystem() {
        rendererCalls.push("appendSystem");
      },
      handlePayload() {},
    },
    setStatus(label, state) {
      statuses.push({ label, state });
    },
    setIntervalFn(callback) {
      pingCallback = callback;
      return 1;
    },
    setTimeoutFn() {
      return 1;
    },
    clearTimeoutFn() {},
    clearIntervalFn() {},
    generateOperationId() {
      return "11111111-1111-4111-8111-111111111111";
    },
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  assert.equal(FakeWebSocket.instances.length, 1);

  const socket = FakeWebSocket.instances[0];
  socket.open();

  const sent = controller.sendText("hello");
  assert.equal(sent, true);
  assert.deepEqual(
    socket.sent.map((entry) => JSON.parse(entry)),
    [
      {
        type: "send",
        text: "hello",
        operation_id: "11111111-1111-4111-8111-111111111111",
      },
    ]
  );

  pingCallback();
  assert.deepEqual(JSON.parse(socket.sent[1]), { type: "ping" });
  assert.deepEqual(statuses.slice(0, 2), [
    { label: "连接中", state: "connecting" },
    { label: "已连接", state: "connected" },
  ]);
  assert.deepEqual(rendererCalls, []);
});

test("connection controller reconnects after close and reports disconnected send attempts", () => {
  FakeWebSocket.instances = [];
  const statuses = [];
  const rendererMessages = [];
  let reconnectCallback = null;

  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: {
      appendSystem(message) {
        rendererMessages.push(message);
      },
      handlePayload() {},
    },
    setStatus(label, state) {
      statuses.push({ label, state });
    },
    setTimeoutFn(callback) {
      reconnectCallback = callback;
      return 1;
    },
    clearTimeoutFn() {},
    setIntervalFn() {
      return 1;
    },
    clearIntervalFn() {},
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  const socket = FakeWebSocket.instances[0];
  socket.emitClose();

  assert.equal(typeof reconnectCallback, "function");
  assert.deepEqual(statuses.slice(-2), [
    { label: "已断开", state: "disconnected" },
    { label: "重连中…", state: "connecting" },
  ]);

  const sent = controller.sendText("offline");
  assert.equal(sent, false);
  assert.deepEqual(rendererMessages, ["未连接到世界频道，正在重连…"]);
  assert.equal(FakeWebSocket.instances.length, 1);

  reconnectCallback();
  assert.equal(FakeWebSocket.instances.length, 2);
});

test("connection controller resends pending text with the same operation id after reconnect", () => {
  FakeWebSocket.instances = [];
  let reconnectCallback = null;
  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    setStatus() {},
    setTimeoutFn(callback) {
      reconnectCallback = callback;
      return 1;
    },
    clearTimeoutFn() {},
    setIntervalFn() {
      return 1;
    },
    clearIntervalFn() {},
    generateOperationId() {
      return "22222222-2222-4222-8222-222222222222";
    },
    userId: 7,
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  const firstSocket = FakeWebSocket.instances[0];
  firstSocket.open();
  assert.equal(controller.sendText("retry me"), true);
  const firstPayload = JSON.parse(firstSocket.sent[0]);

  firstSocket.emitClose();
  reconnectCallback();
  const secondSocket = FakeWebSocket.instances[1];
  secondSocket.open();

  assert.deepEqual(JSON.parse(secondSocket.sent[0]), firstPayload);
  assert.equal(firstPayload.operation_id, "22222222-2222-4222-8222-222222222222");
});

test("matching ack broadcast and explicit error clear pending operations", () => {
  FakeWebSocket.instances = [];
  let reconnectCallback = null;
  const expectedOperationIds = [
    "33333333-3333-4333-8333-333333333331",
    "33333333-3333-4333-8333-333333333332",
    "33333333-3333-4333-8333-333333333333",
  ];
  const operationIds = [...expectedOperationIds];
  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    setStatus() {},
    setTimeoutFn(callback) {
      reconnectCallback = callback;
      return 1;
    },
    clearTimeoutFn() {},
    setIntervalFn() {
      return 1;
    },
    clearIntervalFn() {},
    generateOperationId() {
      return operationIds.shift();
    },
    userId: 7,
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  const firstSocket = FakeWebSocket.instances[0];
  firstSocket.open();
  controller.sendText("acked");
  controller.sendText("broadcast");
  controller.sendText("rejected");
  const sent = firstSocket.sent.map((entry) => JSON.parse(entry));
  assert.deepEqual(
    sent.map((payload) => payload.operation_id),
    expectedOperationIds
  );

  firstSocket.emitMessage({ type: "send_ack", operation_id: sent[0].operation_id, status: "queued" });
  firstSocket.emitMessage({
    type: "message",
    operation_id: sent[1].operation_id,
    id: "different",
    sender: { id: 7 },
  });
  firstSocket.emitMessage({ type: "error", operation_id: sent[2].operation_id, code: "no_trumpet" });
  firstSocket.emitClose();
  reconnectCallback();
  const secondSocket = FakeWebSocket.instances[1];
  secondSocket.open();

  assert.deepEqual(secondSocket.sent, []);
});

test("another sender with the same operation id does not clear pending", () => {
  FakeWebSocket.instances = [];
  let reconnectCallback = null;
  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    setStatus() {},
    setTimeoutFn(callback) {
      reconnectCallback = callback;
      return 1;
    },
    clearTimeoutFn() {},
    setIntervalFn() {
      return 1;
    },
    clearIntervalFn() {},
    generateOperationId() {
      return "44444444-4444-4444-8444-444444444444";
    },
    userId: 7,
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  const firstSocket = FakeWebSocket.instances[0];
  firstSocket.open();
  controller.sendText("mine");
  const sent = JSON.parse(firstSocket.sent[0]);
  firstSocket.emitMessage({
    type: "message",
    operation_id: sent.operation_id,
    sender: { id: 8 },
  });
  firstSocket.emitClose();
  reconnectCallback();
  const secondSocket = FakeWebSocket.instances[1];
  secondSocket.open();

  assert.deepEqual(JSON.parse(secondSocket.sent[0]), sent);
});

test("reconnects and preserves pending when the first resend throws", () => {
  FakeWebSocket.instances = [];
  const reconnectCallbacks = [];
  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    setStatus() {},
    setTimeoutFn(callback, delay) {
      if (delay !== 30000) reconnectCallbacks.push(callback);
      return Symbol("timeout");
    },
    clearTimeoutFn() {},
    setIntervalFn() {
      return 1;
    },
    clearIntervalFn() {},
    generateOperationId() {
      return "55555555-5555-4555-8555-555555555555";
    },
    userId: 7,
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  const firstSocket = FakeWebSocket.instances[0];
  firstSocket.open();
  controller.sendText("retry first");
  const originalPayload = JSON.parse(firstSocket.sent[0]);
  firstSocket.emitClose();
  reconnectCallbacks[0]();

  const secondSocket = FakeWebSocket.instances[1];
  secondSocket.send = () => {
    throw new Error("resend failed");
  };
  secondSocket.open();

  assert.equal(secondSocket.readyState, FakeWebSocket.CLOSED);
  assert.equal(reconnectCallbacks.length, 2);
  reconnectCallbacks[1]();
  const thirdSocket = FakeWebSocket.instances[2];
  thirdSocket.open();
  assert.deepEqual(JSON.parse(thirdSocket.sent[0]), originalPayload);
});

test("reconnects and preserves every pending operation when a middle resend throws", () => {
  FakeWebSocket.instances = [];
  const reconnectCallbacks = [];
  const operationIds = [
    "66666666-6666-4666-8666-666666666661",
    "66666666-6666-4666-8666-666666666662",
  ];
  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    setStatus() {},
    setTimeoutFn(callback, delay) {
      if (delay !== 30000) reconnectCallbacks.push(callback);
      return Symbol("timeout");
    },
    clearTimeoutFn() {},
    setIntervalFn() {
      return 1;
    },
    clearIntervalFn() {},
    generateOperationId() {
      return operationIds.shift();
    },
    userId: 7,
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  const firstSocket = FakeWebSocket.instances[0];
  firstSocket.open();
  controller.sendText("first pending");
  controller.sendText("second pending");
  const originalPayloads = firstSocket.sent.map((entry) => JSON.parse(entry));
  firstSocket.emitClose();
  reconnectCallbacks[0]();

  const secondSocket = FakeWebSocket.instances[1];
  let resendCount = 0;
  secondSocket.send = (payload) => {
    resendCount += 1;
    if (resendCount === 2) throw new Error("middle resend failed");
    secondSocket.sent.push(payload);
  };
  secondSocket.open();

  assert.equal(secondSocket.readyState, FakeWebSocket.CLOSED);
  reconnectCallbacks[1]();
  const thirdSocket = FakeWebSocket.instances[2];
  thirdSocket.open();
  assert.deepEqual(
    thirdSocket.sent.map((entry) => JSON.parse(entry)),
    originalPayloads
  );
});

test("schedules reconnect when closing a failed resend socket throws", () => {
  FakeWebSocket.instances = [];
  const reconnectCallbacks = [];
  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    setStatus() {},
    setTimeoutFn(callback, delay) {
      if (delay !== 30000) reconnectCallbacks.push(callback);
      return Symbol("timeout");
    },
    clearTimeoutFn() {},
    setIntervalFn() {
      return 1;
    },
    clearIntervalFn() {},
    generateOperationId() {
      return "77777777-7777-4777-8777-777777777777";
    },
    userId: 7,
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  controller.connect();
  const firstSocket = FakeWebSocket.instances[0];
  firstSocket.open();
  controller.sendText("close throws");
  const originalPayload = JSON.parse(firstSocket.sent[0]);
  firstSocket.emitClose();
  reconnectCallbacks[0]();

  const secondSocket = FakeWebSocket.instances[1];
  secondSocket.send = () => {
    throw new Error("resend failed");
  };
  secondSocket.close = () => {
    throw new Error("close failed");
  };
  secondSocket.open();

  assert.equal(reconnectCallbacks.length, 2);
  reconnectCallbacks[1]();
  const thirdSocket = FakeWebSocket.instances[2];
  thirdSocket.open();
  assert.deepEqual(JSON.parse(thirdSocket.sent[0]), originalPayload);
});

function createLifecycleHarness({ random = 0.5 } = {}) {
  FakeWebSocket.instances = [];
  const timeouts = [];
  const intervals = [];
  let nextTimerId = 1;

  function addTimer(collection, callback, delay) {
    const timer = { id: nextTimerId, callback, delay, active: true };
    nextTimerId += 1;
    collection.push(timer);
    return timer.id;
  }

  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    reconnectPolicyApi: {
      createReconnectPolicy(options = {}) {
        return global.WebSocketReconnectPolicy.createReconnectPolicy({
          ...options,
          randomFn: () => random,
        });
      },
    },
    setStatus() {},
    setTimeoutFn(callback, delay) {
      return addTimer(timeouts, callback, delay);
    },
    clearTimeoutFn(timerId) {
      const timer = timeouts.find((candidate) => candidate.id === timerId);
      if (timer) timer.active = false;
    },
    setIntervalFn(callback, delay) {
      return addTimer(intervals, callback, delay);
    },
    clearIntervalFn(timerId) {
      const timer = intervals.find((candidate) => candidate.id === timerId);
      if (timer) timer.active = false;
    },
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  return {
    controller,
    intervals,
    sockets: FakeWebSocket.instances,
    activeTimeouts() {
      return timeouts.filter((timer) => timer.active);
    },
    reconnectTimers() {
      return timeouts.filter((timer) => timer.active && timer.delay !== 30000);
    },
    runTimer(timer) {
      assert.equal(timer.active, true);
      timer.active = false;
      timer.callback();
    },
  };
}

test("terminal authentication close codes stop reconnecting", () => {
  for (const code of [4401, 4403]) {
    const harness = createLifecycleHarness();
    harness.controller.connect();

    harness.sockets[0].emitClose(code);

    assert.equal(harness.activeTimeouts().length, 0);
    harness.controller.connect();
    assert.equal(harness.controller.sendText("blocked"), false);
    assert.equal(harness.sockets.length, 1);
  }
});

test("capacity close schedules one short reconnect", () => {
  const harness = createLifecycleHarness({ random: 0 });
  harness.controller.connect();
  const socket = harness.sockets[0];
  socket.open();

  socket.emitClose(4429);
  socket.onclose({ code: 4429 });

  assert.deepEqual(harness.reconnectTimers().map((timer) => timer.delay), [1000]);
});

test("offline sends and connect calls preserve the scheduled retry and growing backoff", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  harness.sockets[0].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  const timer = harness.reconnectTimers()[0];
  for (let attempt = 0; attempt < 5; attempt += 1) {
    assert.equal(harness.controller.sendText("offline"), false);
    harness.controller.connect();
  }
  assert.equal(harness.sockets.length, 1);
  assert.deepEqual(harness.reconnectTimers(), [timer]);
  harness.runTimer(timer);
  assert.equal(harness.sockets.length, 2);
  harness.sockets[1].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  assert.equal(harness.reconnectTimers()[0].delay, 4000);
});

test("page restoration preserves chat backoff until a stable connection", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  harness.sockets[0].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  harness.controller.suspend();
  harness.controller.resume();
  harness.sockets[1].open();
  harness.sockets[1].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  assert.equal(harness.reconnectTimers()[0].delay, 4000);
});

test("opening a chat socket does not reset transient backoff", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  harness.sockets[0].open();
  harness.sockets[0].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  assert.equal(harness.reconnectTimers()[0].delay, 2000);
  harness.runTimer(harness.reconnectTimers()[0]);

  harness.sockets[1].open();
  harness.sockets[1].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);

  assert.equal(harness.reconnectTimers()[0].delay, 4000);
});

test("valid chat messages do not reset a short connection's backoff", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  harness.sockets[0].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  harness.runTimer(harness.reconnectTimers()[0]);
  harness.sockets[1].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  harness.runTimer(harness.reconnectTimers()[0]);

  const socket = harness.sockets[2];
  socket.open();
  socket.emitMessage({ type: "message", id: "valid" });
  assert.ok(harness.activeTimeouts().some((timer) => timer.delay === 30000));
  socket.emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);

  assert.equal(harness.reconnectTimers()[0].delay, 8000);
});

test("short chat connections with history exhaust the fast retry budget", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  const delays = [];
  for (let attempt = 0; attempt < 7; attempt += 1) {
    const socket = harness.sockets.at(-1);
    socket.open();
    socket.emitMessage({ type: "history", messages: [] });
    socket.emitMessage({ type: "status", status: "connected" });
    socket.emitClose(1006);
    const timer = harness.reconnectTimers()[0];
    delays.push(timer.delay);
    harness.runTimer(timer);
  }
  assert.deepEqual(delays, [1500, 1500, 1500, 1500, 1500, 2000, 4000]);
});

test("thirty stable seconds reset chat transient backoff", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  harness.sockets[0].emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);
  harness.runTimer(harness.reconnectTimers()[0]);

  const socket = harness.sockets[1];
  socket.open();
  socket.emitMessage({ type: "history", messages: [] });
  const stabilityTimer = harness.activeTimeouts().find((timer) => timer.delay === 30000);
  harness.runTimer(stabilityTimer);
  socket.emitClose(SERVICE_UNAVAILABLE_CLOSE_CODE);

  assert.equal(harness.reconnectTimers()[0].delay, 2000);
});

test("teardown clears reconnect ping and stability timers", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  const socket = harness.sockets[0];
  socket.open();

  harness.controller.teardown();

  assert.equal(harness.activeTimeouts().length, 0);
  assert.equal(harness.intervals.filter((timer) => timer.active).length, 0);
  assert.equal(socket.readyState, FakeWebSocket.CLOSED);
});

test("suspend releases chat timers and resume resends pending messages with the same id", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  const first = harness.sockets[0];
  first.open();
  assert.equal(harness.controller.sendText("pending before navigation"), true);
  const originalPayload = JSON.parse(first.sent[0]);
  harness.controller.suspend();
  harness.controller.suspend();
  assert.equal(first.readyState, FakeWebSocket.CLOSED);
  assert.equal(harness.activeTimeouts().length, 0);
  assert.equal(harness.intervals.filter((timer) => timer.active).length, 0);
  assert.equal(harness.controller.sendText("suspended"), false);
  harness.controller.connect();
  assert.equal(harness.sockets.length, 1);
  harness.controller.resume();
  harness.controller.resume();
  assert.equal(harness.sockets.length, 2);
  first.open();
  first.emitClose(1006);
  first.emitMessage({ type: "send_ack", operation_id: originalPayload.operation_id });
  harness.sockets[1].open();
  assert.deepEqual(JSON.parse(harness.sockets[1].sent[0]), originalPayload);
  assert.equal(harness.intervals.filter((timer) => timer.active).length, 1);
});

test("suspend cancels a queued chat reconnect and late timer callbacks", () => {
  const harness = createLifecycleHarness();
  harness.controller.connect();
  harness.sockets[0].emitClose(1006);
  const timer = harness.reconnectTimers()[0];
  harness.controller.suspend();
  timer.callback();
  assert.equal(harness.sockets.length, 1);
  harness.controller.resume();
  timer.callback();
  assert.equal(harness.sockets.length, 2);
});

test("resume cannot revive terminal or permanently torn down chat connections", () => {
  for (const code of [4401, 4403]) {
    const harness = createLifecycleHarness();
    harness.controller.connect();
    harness.sockets[0].emitClose(code);
    harness.controller.suspend();
    harness.controller.resume();
    harness.controller.connect();
    assert.equal(harness.sockets.length, 1);
    assert.equal(harness.activeTimeouts().length, 0);
  }
  const harness = createLifecycleHarness();
  harness.controller.connect();
  harness.controller.teardown();
  harness.controller.resume();
  harness.controller.connect();
  assert.equal(harness.controller.sendText("disposed"), false);
  assert.equal(harness.sockets.length, 1);
});

test("wake interrupts long reconnect backoff with throttling and probes half-open sockets", () => {
  FakeWebSocket.instances = [];
  const timeouts = [];
  const intervals = [];
  let nextTimerId = 1;
  let nowMs = 10000;

  function addTimer(collection, callback, delay) {
    const timer = { id: nextTimerId++, callback, delay, active: true };
    collection.push(timer);
    return timer.id;
  }

  const controller = chatWidgetConnection.createConnectionController({
    WebSocketCtor: FakeWebSocket,
    renderer: { appendSystem() {}, handlePayload() {} },
    reconnectPolicyApi: {
      createReconnectPolicy(options = {}) {
        return global.WebSocketReconnectPolicy.createReconnectPolicy({ ...options, randomFn: () => 0.5 });
      },
    },
    connectTimeoutMs: 10000,
    pongTimeoutMs: 8000,
    minWakeIntervalMs: 1500,
    nowFn: () => nowMs,
    setStatus() {},
    setTimeoutFn(callback, delay) {
      return addTimer(timeouts, callback, delay);
    },
    clearTimeoutFn(id) {
      const t = timeouts.find((item) => item.id === id);
      if (t) t.active = false;
    },
    setIntervalFn(callback, delay) {
      return addTimer(intervals, callback, delay);
    },
    clearIntervalFn(id) {
      const t = intervals.find((item) => item.id === id);
      if (t) t.active = false;
    },
    wsUrl: "ws://example.com/ws/chat/world/",
  });

  // 1. Handshake timeout forces stale CONNECTING socket closed and schedules reconnect
  controller.connect();
  assert.equal(FakeWebSocket.instances.length, 1);
  const handshakeTimer = timeouts.find((t) => t.active && t.delay === 10000);
  assert.ok(handshakeTimer);
  handshakeTimer.active = false;
  handshakeTimer.callback();
  assert.equal(FakeWebSocket.instances[0].readyState, FakeWebSocket.CLOSED);

  // 2. wake() immediately interrupts pending reconnect timer, throttled within 1500ms
  assert.equal(controller.wake(), true);
  assert.equal(FakeWebSocket.instances.length, 2);
  FakeWebSocket.instances[1].emitClose(1006);
  nowMs += 500;
  assert.equal(controller.wake(), false);
  assert.equal(FakeWebSocket.instances.length, 2);
  nowMs += 1500;
  assert.equal(controller.wake(), true);
  assert.equal(FakeWebSocket.instances.length, 3);

  // 3. wake() on an OPEN socket sends heartbeat ping and forces reconnect if pong times out
  const openSocket = FakeWebSocket.instances[2];
  openSocket.open();
  nowMs += 2000;
  assert.equal(controller.wake(), true);
  assert.deepEqual(JSON.parse(openSocket.sent[0]), { type: "ping" });
  const pongTimer = timeouts.find((t) => t.active && t.delay === 8000);
  assert.ok(pongTimer);
  pongTimer.active = false;
  pongTimer.callback();
  assert.equal(openSocket.readyState, FakeWebSocket.CLOSED);
  assert.ok(timeouts.some((t) => t.active && t.delay === 1500));
});
