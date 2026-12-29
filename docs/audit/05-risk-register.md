# 05 — Risk Register

**Scope**: Consolidated risk list for Phase 1. Each entry includes file, function, line, trigger, impact, confidence, and a recommended verification test.
**Rule**: No refactor conclusions are proposed. Every risk that is not directly observable in code is marked with a Confidence level.

Severity legend: **Critical / High / Medium / Low**
Confidence legend: **High** = directly observable in code; **Medium** = plausible from code but needs runtime confirmation; **Low** = code smells / hypothetical.

---

## R-01 — `BinaryParcel.from_payload` executes `pickle.loads` on wire bytes

- **Status**: **RESOLVED** (2026-10-10) — GitHub issue #1; see [Resolution](#resolution-2026-10-10-issue-1) below.
- **Severity**: Critical
- **Category**: Security / Message Reliability
- **File / Function / Line**: `src/agentflow/core/parcel.py:142–149`, `BinaryParcel.from_payload`
- **Evidence**:
  ```python
  raw = bytes(payload)[len(BinaryParcel.HEAD):]
  managed = pickle.loads(raw)
  ```
- **Trigger**: Any publisher on the MQTT broker sends a payload whose first bytes are `b"application/pickle|"` followed by a malicious pickle stream.
- **Impact**: Arbitrary code execution in the receiving agent process.
- **Confidence**: High
- **Recommended verification test**: Unit test that constructs a payload using a `__reduce__` gadget that writes a marker file, calls `Parcel.from_payload`, and asserts the marker file exists (in a sandbox).

### Resolution (2026-10-10, issue #1)

**Approach.** Keep the wire format, but replace the unrestricted unpickler with a deny-by-default one. Pickle can only call something it first obtained through `Unpickler.find_class` (REDUCE, INST, OBJ, NEWOBJ and EXT\* all go through it). Refusing every global outside an allowlist therefore closes the code-execution path, and plain data still decodes. Allowlisted globals must also be immutable: otherwise a BUILD opcode applied to the class or function object itself would `setattr` on it, process-wide.

**Scope of change:**

- `src/agentflow/core/parcel.py`
  - `_RestrictedUnpickler.find_class` resolves only allowlisted `(module, name)` pairs. The default allowlist, `DEFAULT_PICKLE_ALLOWED_GLOBALS`, is `builtins.bytearray`, `builtins.complex`, `builtins.set` and `builtins.frozenset`. These are the only globals pickle protocols 3–5 need for plain data.
  - A resolved global is refused unless it is immutable, i.e. a type with `Py_TPFLAGS_IMMUTABLETYPE` or a builtin function. Python-defined classes (Enum, dataclass, `fractions.Fraction`), Python functions and modules are refused even when allowlisted.
  - `builtins.bytearray` resolves to a guard that only rebuilds from bytes. Otherwise `bytearray(<int>)` would let a ~100-byte payload allocate gigabytes.
  - Persistent IDs stay unsupported.
  - New `ParcelDecodeError(TypeError)`. It is raised for refused globals, any unpickling or JSON error, and a non-dict body, in both BinaryParcel and TextParcel.
  - `Parcel.from_payload` / `BinaryParcel.from_payload` take two new keyword-only parameters: `accept_pickle` and `pickle_allowed_globals`.
  - New `parse_pickle_globals()` accepts entries in the form `'module.name'` / `'module:qualname'`.
- `src/agentflow/core/agent.py`: a new optional config section `codec`, with `accept_pickle` (default True) and `pickle_allowed_globals` (default empty).
  - It is read once and validated at construction. A malformed section raises: an unknown key, a non-bool `accept_pickle` (so the string `'false'` cannot silently keep pickle enabled), or a `pickle_allowed_globals` that is not a list.
  - It is applied in `_on_message`.
- `src/agentflow/core/wrapper.py` was removed. It was unused (no reference in `src/`, the tests or the downstream projects), broken (`TextWrapper.wrap` raised NameError on the undefined `VERSION`), and contained a second unrestricted `pickle.loads`.

**Compatibility:**

- Unchanged:
  - Payloads from current senders (`pickle.HIGHEST_PROTOCOL`).
  - Payloads from the downstream-pinned release (default protocol 4).
  - Content made of dict / list / tuple / set / frozenset / str / bytes / bytearray / int / float / complex / bool / None.
- Now refused unless allowlisted:
  - Any other type, e.g. `datetime`, `Decimal`, `OrderedDict` or numpy arrays.
  - Protocol ≤ 2 payloads containing bytes (they use `_codecs.encode`).
- Only immutable types and builtin functions can be allowlisted (e.g. `datetime.datetime`, `decimal.Decimal`, `collections.OrderedDict`). Send values of Python-defined classes as plain data instead.
- Any publisher can call an allowlisted type's constructor, so allowlist only types whose construction has no side effects.

**Verification:**

- `tests/security/test_parcel_pickle_safety.py` (54 tests) covers:
  - a harmless `__reduce__` gadget that must never execute, both directly and via `Agent._on_message`;
  - refusal of unsafe globals such as `os.system`, `subprocess.Popen`, `builtins.eval` / `exec` / `__import__` / `getattr` and the `__builtin__` spelling;
  - refusal of allowlisted mutable globals (a Python class, a Python function, a module), including a BUILD that tries to rewrite an allowlisted class;
  - `bytearray(<int>)` refused;
  - the protocol 0–2 `__builtin__` spelling normalised for set / frozenset / complex, while `__builtin__.reduce` stays refused;
  - persistent IDs;
  - plain-data round-trips for protocols 3–5;
  - the downstream message shapes;
  - the allowlist, the `accept_pickle` opt-out and strict `codec` validation;
  - malformed bodies.

**Known residuals (tracked separately):**

- The size gate before decoding and decoding off the network thread: W-36, issue #34.
- `version` validation, and per-message tracebacks for undecodable traffic: W-37, issue #15.
- Unpickling plain data can still be made expensive, for example with deep nesting or huge containers. Deployments that do not need BinaryParcel can set `codec.accept_pickle: False`.
- Long term, the pickle codec is to be replaced by a versioned envelope (roadmap P2-1).

---

## R-02 — `publish_sync` leaks handler entries and broker subscriptions

- **Status**: **RESOLVED** (2026-07-26) — see [RFC-001](../rfc/RFC-001-publish-sync-subscription-lifecycle.md)
- **Severity**: High
- **Category**: Resource / Message Reliability
- **File / Function / Line** (historical, at time of discovery): `src/agentflow/core/agent.py:321–349`, `Agent.publish_sync`
- **Evidence** (historical): `subscribe(pcl.topic_return, handle_response)` at line 343 wrote into `__topic_handlers`; no matching delete existed anywhere in the file. `MessageBroker` did not define `unsubscribe`; `MqttBroker` did not implement one.
- **Trigger** (historical): Any long-running agent that called `publish_sync` repeatedly.
- **Impact** (historical): Unbounded growth of `__topic_handlers`; unbounded growth of the broker's subscription table for that client.
- **Confidence at discovery**: High
- **Recommended verification test** (was): Loop `publish_sync` N times against a mock broker; assert `len(agent._Agent__topic_handlers)` does not grow.

### Resolution

- **Resolved on**: 2026-07-26
- **RFC**: [RFC-001 — publish_sync subscription lifecycle](../rfc/RFC-001-publish-sync-subscription-lifecycle.md) (Accepted)
- **Scope of change**:
  - `src/agentflow/broker/message_broker.py` — added `MessageBroker.unsubscribe(topic) -> None` as a **non-abstract** method with a default no-op body. Backward compatible with existing third-party subclasses.
  - `src/agentflow/broker/mqtt_broker.py` — added `MqttBroker.unsubscribe(topic)` that delegates to `self._client.unsubscribe(topic)`.
  - `src/agentflow/core/agent.py`:
    - Added `@final Agent.unsubscribe(topic)` — public method symmetric to `Agent.subscribe`. Pops the entry from `__topic_handlers` and calls `broker.unsubscribe` when a broker is attached. Idempotent.
    - `publish_sync` now wraps `publish` + `event.wait` in a `try/finally`. The `finally` block uses an **identity guard** so it only tears down the subscription if `__topic_handlers[topic_return]` is still the specific `handle_response` closure that this call installed. Cleanup exceptions are swallowed via `logger.exception` so they cannot mask the original return value or `TimeoutError`.
    - `handle_response` closure gained a `data_event.event.is_set()` early-return guard so a duplicate arriving before the finally cleanup cannot mutate `data_event.data`.
- **Runtime verification** (as of 2026-07-26):
  - Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit -v`
  - Result: **68 passed, 0 failed, 0 xfailed, 0 xpassed** in 1.90 s.
  - Behaviours directly asserted:
    - **Success cleanup** — `test_topic_handlers_cleaned_after_successful_publish_sync`, `test_broker_subscribe_and_unsubscribe_grow_together_on_success`, `test_broker_unsubscribes_specific_topic_after_success`.
    - **Timeout cleanup** — `test_topic_handlers_cleaned_after_timed_out_publish_sync`, `test_broker_subscribe_and_unsubscribe_grow_together_on_timeout`, `test_broker_unsubscribes_specific_topic_after_timeout`.
    - **Publish-exception cleanup** — `test_publish_sync_subscribes_and_then_unsubscribes_when_publish_raises`.
    - **Late response fallback** — `test_late_response_after_timeout_falls_through_to_on_message`.
    - **Duplicate response fallback** — `test_first_response_returned_and_duplicate_falls_through_to_on_message`.
    - **Identity guard** — `test_identity_guard_preserves_foreign_handler_on_same_topic`.
    - **Concurrent cleanup** — `test_concurrent_publish_sync_with_distinct_topic_wait_all_clean_up`.
  - Test files touching this fix: `tests/unit/core/test_agent_publish_sync.py` (27 tests), `tests/unit/test_mqtt_broker_lifecycle.py` (`unsubscribe` delegation × 2), `tests/unit/test_empty_broker.py` (default no-op path × 3).
- **Known issues NOT resolved by this fix** (tracked separately, out of RFC-001 scope):
  - **R-13** (this register) — `Agent.publish` still swallows broker exceptions; `publish_sync` surfaces them as `TimeoutError` rather than the original exception.
  - **R-04** (this register) — `Agent._on_message` still spawns one short-lived thread per received message.
  - **Side effects of `publish_sync`** (issue #21, found 2026-10-09): it wrote its reply topic into the caller's Parcel, asked the worker for an event, waited forever on `timeout=None` silently, and handed late replies to `on_message`. *Resolved 2026-10-13 (#21):*
    - *The caller's Parcel is untouched, and the waiter is a `threading.Event`.*
    - *`timeout=None` is deprecated.*
    - *Late replies on generated topics are dropped and counted.*
    - *See RFC-014 §2.2 and `tests/unit/core/test_publish_sync_side_effects.py`. The retry returning an earlier call's late reply was already fixed by correlation ids (#36).*
  - **Concurrent same-`topic_wait` race** — two `publish_sync` calls using the same explicit `topic_wait` still collide (`Agent.subscribe` silently overwrites). The new identity guard prevents this fix from making the collision *worse*, but does not resolve the underlying race. **Resolved 2026-07-27 (RFC-006 + RFC-007)**: RFC-006 turned publish_sync-vs-publish_sync collision into a fail-fast `TopicWaitCollisionError`; RFC-007 extended the fail-fast policy to direct `Agent.subscribe` / `Agent.unsubscribe` racing against a `publish_sync` waiter. See [R-14](#r-14--shared-dictionaries-without-locks) for details. **Superseded 2026-10-12 ([RFC-014 §8](../rfc/RFC-014-request-reply-correlation.md), #36)**: concurrent `publish_sync` calls now share the `topic_wait` and each takes the reply carrying its own correlation id. The fail-fast remains against normal subscribe handlers.

---

## R-03 — MQTT reconnect and subscription recovery are not implemented

- **Status**: **RESOLVED** (2026-10-10) — [RFC-005](../rfc/RFC-005-mqtt-subscription-recovery.md) (2026-07-27) added the subscription registry, but recovery never ran in production: the paho client was built with `reconnect_on_failure=False`, so paho's network loop ended on the first connection loss. Re-opened 2026-10-09 as GitHub issue #2; automatic reconnect added 2026-10-10 — see [Follow-up resolution](#follow-up-resolution-2026-10-10-issue-2).
- **Severity**: High
- **Category**: Fault Isolation / Message Reliability
- **File / Function / Line** (historical): `src/agentflow/broker/mqtt_broker.py:17-18` (`reconnect_on_failure=False`); `mqtt_broker.py:52-53` (`_on_disconnect` only logs); `src/agentflow/core/agent.py:509-512` (`_on_connect` early-return via `_connected_once`)
- **Evidence** (historical):
  - MqttBroker was a pass-through with **no subscription registry**.
  - `_on_disconnect` only issued `logger.warning`; `_connect_ok` / `_connected_evt` never cleared.
  - Even if a second `_on_connect` fired, `Agent._connected_once` would return early — no path could re-issue prior `client.subscribe` calls.
  - `stop()` set no observable flag; a late `_on_connect` callback still delegated to the notifier.
- **Trigger** (historical): MQTT broker restart or transient network loss; also stop / late-callback race.
- **Impact** (historical): Agent silently deaf after any disconnect. Prior `subscribe(topic, handler)` bindings held in `Agent.__topic_handlers` still existed but no messages arrived because the broker-side subscription was gone. Stop / reconnect race could resurface the notifier after the caller had already asked to terminate.
- **Confidence at discovery**: High.
- **Recommended verification test** (was): Use toxiproxy to sever the MQTT TCP connection for 3 seconds, restore it, and verify whether messages published to previously-subscribed topics still arrive at the agent.

### Runtime confirmation (before fix)

R-03 was upgraded from static-code to runtime-confirmed via 32 characterization tests in `tests/unit/test_mqtt_broker_reconnect.py` (RFC-005 §2). Six aspirational tests were marked `xfail(strict=True)` and formed the acceptance-check set.

### Resolution

- **Resolved on**: 2026-07-27
- **RFC**: [RFC-005 — MQTT subscription recovery](../rfc/RFC-005-mqtt-subscription-recovery.md) (Implemented)

**Final implementation** (Option C from RFC-005 §5 — MqttBroker owns the desired-state registry):

- `MqttBroker` now maintains a thread-safe `_registry: Dict[str, Any]` (topic → data_type) protected by `_state_lock`.
- Lifecycle state: `_connected`, `_ever_connected`, `_stopping`, `_last_disconnect_was_planned` — all under the same lock.
- Recovery metrics: `_resubscribe_success_count`, `_resubscribe_error_count`, `_recovery_run_count`. Exposed via `recovery_metrics()` snapshot.
- **`subscribe(topic, data_type)`**: writes registry under lock; forwards to `client.subscribe` only when `_connected=True`. Returns `None` if disconnected or stopping.
- **`unsubscribe(topic)`**: symmetric — deletes registry entry; forwards only when connected.
- **`_on_connect(rc=0)`**: under lock, checks `_stopping` (returns early if True), classifies first vs subsequent via `_ever_connected`, marks `_connected=True`, and snapshots the registry for reconnect. Outside the lock: runs `_recover_subscriptions` on the snapshot (skipped on first connect), then notifies the notifier. `_connected_evt.set()` in a `finally`.
- **`_recover_subscriptions`**: iterates the snapshot **outside** the lock; before each `client.subscribe(topic)`, re-acquires the lock briefly to re-check `_stopping` (breaks if True) and re-check `topic in _registry` (skips if removed).
- **`_on_disconnect`**: under lock, classifies planned (rc==0 or `_stopping=True`) vs unexpected; clears `_connected`; sets `_last_disconnect_was_planned`. Outside the lock: clears `_connect_ok` and `_connected_evt`. Registry is **preserved**.
- **`stop()`**: flips `_stopping=True` **before** `client.disconnect()` so any inline callback observes the flag.
- **Observability surface** (additive): `last_disconnect_was_planned` property; `recovery_metrics()` method.

### Lifecycle summary

- **Connected**: `subscribe`/`unsubscribe` immediately forward to client + update registry.
- **Disconnected**: `subscribe`/`unsubscribe` only update the registry; no client call.
- **Reconnect**: `_on_connect` snapshots the registry, runs `_recover_subscriptions` (per-topic try/except; recheck `_stopping` and `topic in _registry` between iterations); then notifies notifier.
- **Stopped**: `subscribe`/`unsubscribe` return `None` without touching either the registry or the client; `_on_connect` skips both recovery and notifier delegation.

### Race handling

- **stop vs on_connect**: `stop()` acquires `_state_lock`, sets `_stopping=True`, releases, then calls `client.disconnect()`. Any callback that arrives inline or after observes the flag and short-circuits.
- **stop during recovery**: recovery re-checks `_stopping` between topics; a stop() during recovery causes the loop to break with a WARNING that records `queue_depth` / `active_workers` (via broker's own log wording — not the dispatcher's).
- **unsubscribe during recovery**: recovery re-checks `topic in _registry` between iterations; a topic unsubscribed after snapshot capture is skipped.
- **subscribe during recovery**: new subscribe writes to registry under lock and is preserved for the next reconnect (or immediately forwards if `_connected=True`).
- **Lock hygiene**: `_state_lock` is **never** held across `client.subscribe` / `client.unsubscribe` / `client.publish` / `client.disconnect` / `client.loop_stop`. Verified by three dedicated tests using a spy that would deadlock if the lock were held.

### Failure isolation

- Per-topic recovery wraps each `client.subscribe(topic)` in `try/except Exception`. Failures increment `_resubscribe_error_count` and log at ERROR; the loop **continues** with the next topic.
- `BaseException` subclasses (`KeyboardInterrupt`, `SystemExit`, `GeneratorExit`) propagate — consistent with RFC-004 §7.10.
- Direct `broker.subscribe` / `broker.unsubscribe` on the connected path: exception from `client.subscribe` propagates to the caller; registry has already been updated before the client call raised (verified).

### Runtime verification (as of 2026-07-27)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
- Result: **216 passed, 0 failed, 0 xfailed, 0 xpassed** in 3.34 s.
- R-03 dedicated file `tests/unit/test_mqtt_broker_reconnect.py` — **48 passed** (16 categories per RFC-005 §7).
- The 6 aspirational strict xfails from the R-03 characterization all **converted to passing tests**:
  - `test_recovery_resubscribes_all_registered_topics_on_reconnect`
  - `test_recovery_does_not_resurrect_unsubscribed_topic`
  - `test_on_connect_after_stop_does_not_notify_notifier`
  - `test_on_disconnect_distinguishes_planned_from_unexpected`
  - `test_on_disconnect_clears_connect_ok_flag`
  - `test_broker_maintains_subscription_registry` (was `test_broker_should_expose_active_subscriptions_after_subscribe`)
- R-02 (27), R-04 (33), R-05 (21), R-13 (46) tests all pass **unchanged** — no regression from the broker refactor.

### Observable behavioural changes

Three narrow, all in the recovery / safety direction:

1. `broker.subscribe(topic, data_type)` and `broker.unsubscribe(topic)` return `None` when the broker is currently disconnected or has been stopped — previously they always attempted a client call (with undefined paho behaviour when disconnected).
2. After `stop()`, `broker.subscribe` / `broker.unsubscribe` are silent no-ops (return `None`, no registry write, no client call) — previously they forwarded to paho regardless.
3. `_on_disconnect` now clears `_connect_ok` and `_connected_evt` and records `last_disconnect_was_planned` — previously those flags were sticky-true after first successful connect.

Callers that read `broker._connect_ok` as "was ever successfully connected" would notice the change; nothing in the codebase relied on that reading.

### Known issues NOT resolved by this fix

- **R-01** — `BinaryParcel.pickle.loads` on wire bytes.
- **Custom retry / backoff policy**: `reconnect_on_failure=False` is unchanged. Recovery only runs when paho drives an `_on_connect` callback; AgentFlow does not itself reconnect.
- **Offline publish queue**: `publish()` while disconnected still calls `client.publish` (paho decides).
- **Stable `client_id`** management: ~~paho auto-generates~~. *Corrected 2026-10-12 (#17): paho 2.x generates an id at construction only for MQTT 3.1; with MQTT 3.1.1 it sent a zero-length id, and replaced it only when a broker refused it (CONNACK 2) and reconnect_on_failure was on. Resolved by #17: the `client_id` option (default `'{name}-{agent_id:.12}'`).*
- **Persistent MQTT session** (`clean_start=False`): not enabled — RFC-005 §Appendix B lists this as a future fast-path optimisation. *Available since #17 as the opt-in `clean_session: false` option; see RFC-015 §6.*
- **Broker-cluster failover**: not implemented.
- **Connection generation / epoch counter** (RFC-005 Option E): not implemented; `_ever_connected` boolean suffices for first-vs-reconnect classification.
- **External metrics export** (Prometheus / OpenTelemetry): only in-process `recovery_metrics()` snapshot.

### Follow-up resolution (2026-10-10, issue #2)

**Why RFC-005 was not enough.** The bullet above ("`reconnect_on_failure=False` is unchanged … AgentFlow does not itself reconnect") was the whole defect. In paho 2.1.0, `loop_forever()` (the `loop_start()` thread) exits on the first connection loss when `reconnect_on_failure` is False. No further CONNACK arrives, so `_recover_subscriptions` never ran outside the mocked unit tests. Meanwhile `state` stayed RUNNING and `Agent.is_active()` stayed True, while every publish failed with `BROKER_DISCONNECTED`. The 48 RFC-005 tests drive `_on_connect` / `_on_disconnect` by hand on a MagicMock client, so they could not observe this.

**Scope of change:**

- `src/agentflow/broker/mqtt_broker.py`
  - The client is built with `reconnect_on_failure=True`.
  - `start()` calls `reconnect_delay_set()` from the new options `reconnect_min_delay` / `reconnect_max_delay` (default 1 s … 30 s). Invalid values fall back to the defaults with a WARNING instead of raising.
  - `reconnect: False` restores the legacy behaviour: `_on_disconnect` calls `loop_stop()` from the network thread. `disconnect()` would not work there, because paho resets the state to CONNECTION_LOST after the callback returns.
  - The same `loop_stop()` ends the loop when a `wait=False` broker's FIRST connection is refused or dropped. Nobody awaits that connection, and stop() refuses STARTING, so the retries could otherwise never be ended.
  - New `connect_timeout` option (default 2 s; paho's own default is 5 s) bounds each reconnect TCP connect. A reconnect blocked by a network partition therefore fits inside the 5 s worker/broker stop budgets. Not bounded: DNS resolution, and hosts that resolve to N addresses (up to N × `connect_timeout`).
  - After `loop_stop()`, the stop helper and the start-rollback primitive close any socket left by a reconnect that completed after `disconnect()` had already run.
  - `_on_disconnect` reports `notifier._on_disconnect(planned)` unless stop() has fenced callbacks.
  - Exceptions from `notifier._on_connect` / `_on_disconnect` are contained (W-43). Before this, an `_on_connect` exception propagated into paho and killed the network thread, and with it every later reconnect.
- `src/agentflow/broker/notifier.py`: new non-abstract `BrokerNotifier._on_disconnect(planned)`, a default no-op, so existing subclasses stay valid.
- `src/agentflow/core/agent.py` (additive public API):
  - `Agent.is_connected()`.
  - Hooks `on_disconnected()`, called once per unexpected loss of an established connection, and `on_reconnected()`, called after every reconnect. Both run on a short-lived daemon thread, never on the paho thread.
  - `on_connected()` still runs once. The one-time holon setup is not repeated on reconnect, because the broker registry restores the subscriptions.
  - `__deactivating` clears the link state after `broker.stop()`, so `is_connected()` is False once the agent has stopped.

**Verification:**

- `tests/wire/` (new `wire` marker) drives a REAL paho client against `tests/fakes/mini_mqtt_server.py`, an in-process loopback MQTT 3.1.1 server. It covers:
  - reconnect plus re-subscribe after a server-side drop;
  - publish recovery;
  - disconnect reporting;
  - notifier exception containment;
  - the `reconnect: False` opt-out;
  - stop() during back-off (bounded, no retries afterwards);
  - stop() and Agent.terminate() during a partition-blocked reconnect (simulated black-holed connect), staying within budget;
  - a refused CONNACK at start() leaving no background retries, for both `wait=True` and `wait=False`;
  - an end-to-end Agent in thread mode.
- Mock-based contracts are in `tests/unit/test_mqtt_broker_auto_reconnect.py` and `tests/unit/core/test_agent_connection_state.py`.

**Known residuals (tracked separately):**

- **W-24 / issue #60.** If start() hits START_TIMEOUT while the startup helper is still wedged in `connect()`, and that helper later succeeds, the orphaned client now keeps reconnecting in the background. Previously it died at its first connection loss. Its callbacks stay fenced.
- `register_child` is still sent only on the first connection (issue #6).
- Subscriptions made before the first CONNACK are still not sent (issue #54). *Resolved 2026-10-12 (#54): every CONNACK, the first included, replays the registry. See RFC-005 §7.3 / §7.5 and `tests/unit/test_mqtt_broker_first_connect.py` / `tests/wire/test_first_connect_subscriptions_wire.py`. `recovery_run_count` now also counts a first connection that had topics to replay. This holds inside MqttBroker: `Agent.subscribe` still does nothing at the broker before the Agent has one (for example in `on_activating`), and each start retry builds a new broker without the old one's registry (issue #18).*
- Subscription results were never checked (issue #53). *Resolved 2026-10-12 (#53):*
  - *A SUBACK refusal is logged at WARNING. It is counted in `failed_subscriptions` instead of `active_subscriptions`, and retried on the next CONNACK.*
  - *A resubscribe's paho rc is checked.*
  - *An invalid filter raises before it enters the registry, and before `Agent.subscribe` registers anything.*
  - *A failed topic counts as active again only once a SUBACK grants it.*
  - *SUBACKs are matched to their topic only on the connection their SUBSCRIBE went out on.*
  - *See RFC-005 §7.12, `tests/unit/test_mqtt_broker_subscribe_results.py` and `tests/wire/test_suback_wire.py`.*
- Publishes made while disconnected are still dropped by `Agent.publish` (issue #4).

---

## R-04 — Per-message unbounded thread creation

- **Status**: **RESOLVED** (2026-07-26) — see [RFC-004](../rfc/RFC-004-bounded-message-dispatch.md)
- **Severity**: High
- **Category**: Concurrency / Resource
- **File / Function / Line** (historical): `src/agentflow/core/agent.py` inside `Agent._on_message`
- **Evidence** (historical): `threading.Thread(target=handle_message, args=(topic_handler, topic, pcl)).start()` — one fresh non-daemon `threading.Thread` per received message. No pool, no queue, no upper bound on concurrency, no framework-side ownership of the spawned thread.
- **Trigger** (historical): Any inbound message stream — a burst of N messages spawned N native threads simultaneously.
- **Impact** (historical): (a) thread count grew unbounded with inbound rate; (b) no bounded queue meant no backpressure; (c) non-daemon threads blocked interpreter exit; (d) `Agent.terminate()` returned immediately without waiting for or observing handler threads; (e) same-topic handlers ran concurrently with unspecified completion order.
- **Confidence at discovery**: High
- **Recommended verification test** (was): publish 10k messages at high rate to a single subscribed topic; monitor `threading.active_count()` and process behaviour on shutdown.

### Runtime confirmation (before fix)

R-04 was upgraded from static-code to runtime-confirmed via 16 characterization tests in `tests/unit/core/test_agent_message_threading.py` (RFC-004 §2). Specifically:

- 100 / 500 / 1000 deliveries each produced N `threading.Thread` objects (`test_N_messages_create_N_threads`).
- Slow handlers caused `active_count` to scale 1:1 with delivered N (`test_slow_handler_active_thread_count_scales_with_n`).
- `Agent.terminate()` returned in < 0.2 s regardless of live handler threads.
- Handler threads were non-daemon.
- Same-topic messages executed concurrently; completion order matched release order rather than delivery order.

### Resolution

- **Resolved on**: 2026-07-26
- **RFC**: [RFC-004 — bounded message dispatch](../rfc/RFC-004-bounded-message-dispatch.md) (Implemented)

**Final implementation** (RFC-004 first-phase scope):

- New file `src/agentflow/core/dispatcher.py` — `MessageDispatcher` (bounded) + `LegacyPerMessageDispatcher` (deprecated shim).
- `MessageDispatcher`:
  - Fixed pool of **daemon** consumer threads (default `workers=8`, configurable).
  - Bounded `queue.Queue(maxsize=queue_capacity)` (default `1024`, configurable).
  - Overflow policy `drop_newest` (only policy implemented in this phase): `put_nowait` on full → `dropped_message_count` +1 → rate-limited WARNING → `enqueue()` returns `False`. Never raises to the caller.
  - **Broker-callback safety invariant** (RFC-004 §7.3): `_on_message` invoked from the paho loop thread never sees `queue.Full`.
  - **Lazy initialization**: dispatcher created on the first `Agent._on_message` call under `_dispatcher_init_lock` (double-check lock). See "RFC vs implementation" below.
  - **Graceful bounded shutdown**: `stop(timeout_s)` sets `_accepting=False`, posts one sentinel per worker, joins each with the remaining budget from a single monotonic deadline. Consumers pull sentinel from tail of queue after processing all previously-enqueued tasks.
  - **Thread-safe metrics** via `_metrics_lock`: `active_workers`, `queue_depth`, `dropped_message_count`, `rejected_after_stop_count`, `processed_count`, `error_count`. `metrics_snapshot()` returns a coherent single-lock dict.
  - **Handler-exception isolation**: consumer's `except Exception` catches ordinary errors and increments `error_count`; `BaseException` (`KeyboardInterrupt`, `SystemExit`, `GeneratorExit`) propagates out and terminates that consumer (RFC-004 §7.10). `queue.task_done()` runs in a `finally` block for every dequeued item, including sentinels and BaseException paths.
- `Agent`:
  - `_on_message` now enqueues via `self._get_dispatcher().enqueue(handle_message, topic=topic)` instead of spawning a per-message Thread.
  - `terminate()` calls `self._dispatcher.stop()` before `self._agent_worker.stop()`.
  - Public signatures `publish` / `publish_sync` / `subscribe` / `unsubscribe` / `_publish_or_raise` unchanged.
  - Legacy escape hatch: `agent_config['dispatch']['mode']='per_message_thread'` restores byte-for-byte pre-RFC-004 behaviour and emits a `DeprecationWarning` at `Agent.__init__`.

### Race fixes (linearization)

Two additional races were identified and fixed after the first-phase implementation:

- **enqueue check-then-put race**: `_accepting` check and `queue.put_nowait` were originally outside `_state_lock`. A concurrent `stop()` could interleave: set `_accepting=False`, post the sentinel, and then the enqueue's `put_nowait` would land the task AFTER the sentinel — but `enqueue()` returned `True`. Consumers took the sentinel first, exited, and the task was never executed. **Fixed** by performing the check + `put_nowait` atomically under `_state_lock`. Deterministic reproduction: `test_race_stop_wins_between_enqueue_check_and_put_deterministic` (fails pre-fix, passes post-fix).
- **Concurrent-stop race**: two threads calling `stop()` simultaneously — the second thread saw `_stopped=True` and returned `bool(self._stop_result)` before the first thread had set `_stop_result`, yielding `False` while the first thread returned `True`. **Fixed** by adding `_stop_complete_event`: only the first caller executes the actual shutdown; subsequent callers wait on the event and return the coherent cached `_stop_result`. Deterministic reproduction: `test_concurrent_stop_calls_execute_actual_shutdown_only_once` (fails pre-fix with `[False, False, False, False, True]`, passes post-fix).

Post-fix linearization invariants (all runtime-verified):

- Every `enqueue()` returning `True` is executed by a consumer before a successful `stop()` returns.
- Every `enqueue()` returning `False` does NOT execute the task.
- Sentinel items also go through `queue.task_done()` — `_queue.unfinished_tasks == 0` after clean shutdown.
- Concurrent `stop()` callers post exactly `workers` sentinels total and all observe the same True/False outcome.

### Runtime verification (as of 2026-07-26)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
- Result: **168 passed, 0 failed, 0 xfailed, 0 xpassed** in 3.27 s.
- R-04 dedicated file `tests/unit/core/test_agent_message_threading.py` — **33 passed**.
- 5 independent re-runs of the race stress suite — 4/4 passing every time; no flakes observed.
- R-02 (27), R-05 (21), R-13 (46) tests all pass **unchanged** — no regression from the dispatcher integration or the race fixes.

### RFC vs implementation difference

RFC-004 §7.16 recommended **eager dispatcher initialization at `_activate` time** (RFC-001 boundary, inside the worker context) for determinism. The implementation diverges to **lazy first-message initialization** for one reason:

- Existing R-02 / R-05 / R-13 tests bypass `_activate` and construct Agents directly with `_broker` / `_agent_worker` set manually. Eager `_activate`-time initialization would either require dispatcher construction in `__init__` (spawning consumer threads even for tests that never receive a message — noisy) or require rewriting ~90 existing tests to call `_activate`.

The two determinism guarantees the RFC cited (dispatcher exists before first message; no race between dispatcher construction and message dispatch) are preserved via **double-check locking** in `Agent._get_dispatcher()`:

```python
if self._dispatcher is None:
    with self._dispatcher_init_lock:
        if self._dispatcher is None:
            self._dispatcher = self.__create_dispatcher()
return self._dispatcher
```

The first `_on_message` call constructs the dispatcher under the lock; concurrent callers wait on the lock and observe the completed object. Subsequent calls hit the lock-free fast path. Symmetric with the broker in that both are created on first use; asymmetric with the broker in that the broker is still created inside `_activate` (RFC-001) — a follow-up RFC may unify these lifecycles as part of ProcessWorker rework.

### Known issues NOT resolved by this fix (tracked separately)

- **R-01** — `BinaryParcel.pickle.loads` on wire bytes.
- **R-03** — MQTT reconnect + re-subscribe.
- **`overflow_policy` variants**: `drop_oldest`, `block`, `raise` are **not implemented** in this phase (RFC-004 §7.3 opt-ins). Only `drop_newest` is supported.
- **Per-topic serial queue** (RFC-004 Option E): same-topic ordering is not enforced. Deferred to a follow-up RFC iff ordering becomes required.
- **ProcessWorker dispatcher semantics**: dispatcher is per-Agent-instance; in a hypothetical ProcessWorker future, dispatcher would live in the child process. Out of RFC-004 scope.
- **External metrics export** (Prometheus / OpenTelemetry): only in-process attributes + log lines are exposed.
- **Legacy `per_message_thread` mode removal**: escape hatch is deprecated but still functional; RFC-004 §7.13 targets removal in Release N+2 with a hard `ValueError`. *Since issue #75 (2026-10-13), its `stop()` reports whether its handler threads have finished, instead of always `True`; it waits for them only when given a timeout. A handler thread is tracked from before it starts until its task returns, so concurrent enqueues cannot hide one, and `stop()` from a handler leaves that handler out.*
- **`publish_sync` inside a handler** (issue #7, found 2026-10-09): the reply was queued for the same consumers, one of which the waiting handler held, so nested calls timed out. *Resolved 2026-10-12 (#7):*
  - *Replies have their own one-consumer lane (RFC-004 §9 amended), with a byte budget of their own and a queue of at least 1024.*
  - *Verified by `tests/unit/core/test_publish_sync_in_handlers.py` and `tests/wire/test_publish_sync_in_handler_wire.py`.*

---

## R-05 — Suspected reply loop on error paths and on default handlers

- **Status**: **RESOLVED** (2026-07-26) — see [RFC-003](../rfc/RFC-003-auto-reply-contract.md)
- **Severity**: High
- **Category**: Correctness / Message Reliability
- **File / Function / Line** (historical): `src/agentflow/core/agent.py:543–555` in `_on_message.handle_message`; `parcel.py:95–107` (`topic_return` survives round-trip via `_get_managed_data` / `_set_managed_data`)
- **Evidence** (historical):
  - The dispatch always called `self.publish(pcl.topic_return, data_resp)` when `p.topic_return` was truthy — including on the fall-through-to-on_message path.
  - On exception, `data_resp = p` — and `p.topic_return` was still set → the reply parcel itself carried `topic_return`, seeding a cycle whenever the broker delivered the reply back to the same agent (paho self-echo) or to a peer whose handler also produced a Parcel-with-topic_return.
- **Trigger** (historical): Handler exception + broker self-echo; handler returns Parcel-with-topic_return + broker self-echo; two-agent mutual reply where both handlers return Parcel-with-topic_return.
- **Impact** (historical): Infinite reply loop, broker flood.
- **Confidence at discovery**: Medium.
- **Recommended verification test** (was): Run a scripted `publish_sync` where the responder raises; observe broker traffic on the return topic.

### Runtime confirmation (before fix)

R-05 was upgraded from "suspected" to "confirmed by runtime evidence" via `tests/unit/core/test_agent_reply_behavior.py`. Three concrete loop patterns were reproduced against a bounded FakeBroker with self-echo:

1. **Handler exception loop** — `test_scenario_9_handler_exception_creates_reply_loop_bounded_by_broker` hit the 20-publish bound.
2. **Handler-returns-loopy-Parcel loop** — `test_scenario_4_5_handler_returns_topic_return_parcel_creates_loop` hit the 20-publish bound.
3. **Two-agent mutual reply loop** — `test_scenario_6_two_agent_reply_loop_via_hub_broker` hit the 30-publish bound via a shared hub broker.

### Resolution

- **Resolved on**: 2026-07-26
- **RFC**: [RFC-003 — auto-reply contract](../rfc/RFC-003-auto-reply-contract.md) (Implemented)
- **Scope of change**: `src/agentflow/core/agent.py` — `Agent._on_message` (`@final`, public signature unchanged). Three rules now hold together:
  - **R-fallback-silent**: `is_specific_handler = topic in self.__topic_handlers` is computed at dispatch. Auto-reply is emitted **iff** `pcl.topic_return` is truthy AND `is_specific_handler` is `True`. Fall-through to `on_message` still runs the handler but never publishes an implicit reply.
  - **R-strip-topic_return**: before publishing an auto-reply, if `data_resp` is a `Parcel` whose `topic_return` is truthy, the framework reconstructs a fresh parcel via `type(data_resp)(data_resp.content)`, copies `.error`, and uses it as the reply. The handler's returned object is not mutated.
  - **R-exception-fresh**: on handler exception, the reply is a new `Parcel.from_content(None)` with `.error = str(ex)`. The incoming parcel `p` is not mutated; handlers that store a reference to `p` observe its original state. *Amended 2026-10-13 (issue #68):*
    - *`.error` names the exception type only; the message stays in the responder's log. `errors.expose_details` restores `str(ex)`.*
    - *`publish_sync(..., raise_on_error=True)` raises `RemoteError`.*
    - *Verified by `tests/unit/core/test_error_replies.py`.*
    - *A structured error (code, retryable) stays with the envelope redesign (P2-1).*
- **Public API impact**: none. `Agent.publish` / `subscribe` / `unsubscribe` / `publish_sync` / `_publish_or_raise` all unchanged. *(As of RFC-003. Since #68, `publish_sync` takes `raise_on_error`, `RemoteError` is new, and the Agent config has an `errors` section; see the amendment above.)* `Parcel` / `TextParcel` / `BinaryParcel` / `HEAD` / envelope fields unchanged. Wire format unchanged. `MessageBroker` / `MqttBroker` API unchanged.
- **Observable behavioural changes** (three; all narrow, all in the loop-prevention direction):
  1. A topic that is subscribed but has no specific handler no longer produces an implicit auto-reply when a message with `topic_return` arrives; the message dispatches to `on_message` default (no-op) and no publish is emitted.
  2. Auto-reply parcels never carry `topic_return` on the wire. A handler that returns a `Parcel` with `topic_return` set observes the reply carrying `topic_return=None` after reconstruction, while the handler's own returned object is left intact.
  3. Handler exceptions no longer mutate the incoming parcel; handlers that stored a reference to their input parcel see its original `content`, `error`, and `topic_return`.
- **Runtime verification** (as of 2026-07-26):
  - Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
  - Result: **135 passed, 0 failed, 0 xfailed, 0 xpassed** in 2.73 s.
  - The three previously loop-forcing scenarios (`test_scenario_9_...`, `test_scenario_4_5_...`, `test_scenario_6_...`) were rewritten to assert termination and each observes ≤ 3 publishes instead of hitting the 20/30 bound.
  - Normal request-response paths verified: `test_scenario_1` (no topic_return), `test_scenario_2` (None), `test_scenario_3` (scalar), `test_scenario_4` (Parcel), `test_publish_sync_happy_path_still_works_under_RFC_003`.
  - Rule verification: `test_default_on_message_does_not_auto_reply_when_no_specific_handler` (R-fallback-silent), 5 tests under R-strip-topic_return, 3 tests under R-exception-fresh.
- **No regression**: RFC-001's 27 R-02 cleanup tests and RFC-002's 46 R-13 fast-fail tests both continue to pass unchanged. `test_publish_sync_late_reply_after_cleanup_is_silently_dropped` explicitly validates the RFC-003 × RFC-001 interaction.
- **Known issues NOT resolved by this fix** (tracked separately):
  - **R-01** — `BinaryParcel.pickle.loads` on wire bytes.
  - **R-03** — MQTT reconnect + re-subscribe.
  - **R-04** — `Agent._on_message` still spawns one short-lived thread per received message.
  - **Concurrent same-`topic_wait` race** — `Agent.subscribe` silent overwrite on duplicate registrations.
  - **Broker-side `MessageInfo`** — `MqttBroker.publish` still discards paho `MessageInfo` (rc/mid); deferred to a future RFC on broker observability.

---

## R-06 — Process-mode pickling of Agent + ProcessWorker lifecycle

- **Status**: **PARTIALLY RESOLVED** (2026-07-28) — R-06.1 / R-06.2 / R-06.4 addressed by [RFC-008](../rfc/RFC-008-process-worker-lifecycle.md); R-06.3 and child-exception forwarding remain Deferred / Open.
- **Severity**: High
- **Category**: Process / Correctness
- **File / Function / Line** (historical): `src/agentflow/core/agent_worker.py:56–65`, `ProcessWorker.start`
- **Evidence** (historical): `multiprocessing.Process(target=self.initiator_agent._activate, args=(cfg,))` required pickling the bound method → the Agent → its `_handlers_lock: threading.RLock` (introduced by RFC-006 / RFC-007). `RLock` is not picklable. Every `start_process()` call raised `TypeError: cannot pickle '_thread.RLock' object` at pickle time in the parent; no child was ever launched. Additionally `ProcessWorker.stop()` called `Process.join()` with no timeout — a wedged child hung the caller forever; `Process.daemon = False` (unchanged); no liveness / exitcode / restart API; parent-side Agent state (`_broker`, `_dispatcher`, `__topic_handlers`) never populated because `_activate` runs in the child.
- **Trigger** (historical): Default configuration (`CONCURRENCY_TYPE='process'`, `agent.py:75–76`) — every `start_process()` call, regardless of user handlers.
- **Impact** (historical): `spawn` failed at pickle time; process mode was effectively dead. Any user who selected process mode (the framework default) saw the framework fall over. Once a child would have started, `stop()` had no bounded shutdown path.
- **Confidence at discovery**: Medium (Agent-worker cycle + lock pickling both suspect). Upgraded to **High** on 2026-07-27 via 27 characterisation tests in `tests/unit/core/test_process_worker_lifecycle.py` (RFC-008 §2), including runtime confirmation that `Agent` was unpicklable due to `_handlers_lock`, that `ProcessWorker.start` raised at pickle time, and that `stop()` hung on a wedged child.

### Sub-risk breakdown

| ID | Sub-risk | Status |
|---|---|---|
| **R-06.1** | Spawn pickle failure (Agent's `_handlers_lock: RLock` is not picklable → `ProcessWorker.start` raises at pickle time; no child ever launches) | **RESOLVED** (RFC-008) |
| **R-06.2** | Unbounded `Process.join()` in `stop()` (wedged child blocks the caller forever; no `terminate` / `kill` fallback; no `Optional[int]` exitcode return) | **RESOLVED** (RFC-008) |
| **R-06.3** | No heartbeat / liveness / automatic restart on child crash (parent has no watchdog; a dead child is only observable via post-hoc `stop()` + `exitcode`) | **DEFERRED / OPEN** (out of RFC-008 scope) |
| **R-06.4** | Parent-side Agent state divergence (parent-side `_broker` / `_dispatcher` / `__topic_handlers` never populate because `_activate` runs in the child; parent-side `publish` / `subscribe` do not proxy) | **DOCUMENTED architectural constraint** (RFC-008 §6.5, §7.16, §7.17) |
| **R-06.5** | Windows orphan child on a start-time pickle failure (CreateProcess runs before the Agent is pickled into the child; on failure the child exists but `Process.start()` never records it, and it later duplicates a recycled parent handle, corrupting the next spawn) | **RESOLVED** (2026-10-11, #48) |
| Child exception forwarding | No IPC surface for child-side handler exceptions; parent observes only exit code | **DEFERRED / OPEN** (out of RFC-008 scope) |

### Resolution (R-06.5, 2026-10-11, #48)

- **Found by**: the intermittent Windows failures of the ProcessWorker spawn tests (WinError 5/6, EOFError, exitcode 1). They always followed a start-pickle-failure test.
- **Cause**: `multiprocessing.popen_spawn_win32.Popen` calls `CreateProcess` first and pickles the Process object afterwards. When `Agent.__getstate__` raised, the child already existed, but `Process.start()` never stored the Popen. Its finalizer then closed the parent's pipe handle while the orphaned child was still starting; the child later duplicated whatever handle reused that number. POSIX spawn pickles first and is unaffected.
- **Fix**: on Windows, `ProcessWorker` starts its child through `_WorkerProcess`, whose `_OrphanSafePopen` terminates the just-created child, and waits for it to exit, before re-raising. Agents that carry multiprocessing primitives (Queue, Event) still start, because nothing is pre-pickled.
- **Verification**: `test_start_pickle_failure_leaves_no_orphan_child_on_windows` records the child pid at `CreateProcess` and asserts that the child has exited when `start()` raises; it failed 5/5 before the fix. The two spawn tests previously marked as known-flaky on Windows now run unmarked.

### Resolution (R-06.1 / R-06.2 / R-06.4)

- **Resolved on**: 2026-07-28
- **RFC**: [RFC-008 — ProcessWorker lifecycle](../rfc/RFC-008-process-worker-lifecycle.md) (Implemented)

**Final implementation** (RFC-008 first-phase scope):

**Agent pickle protocol** (`src/agentflow/core/agent.py`):

- `Agent.__getstate__` / `__setstate__` implement the pickle protocol. A `_RUNTIME_ONLY_FIELDS` whitelist excludes non-picklable / not-meaningful-in-child fields: `_handlers_lock`, `_dispatcher_init_lock`, `_dispatcher`, `_broker`, `_agent_worker`, `_message_broker`, `_children`, `_parents`. *Since issue #75 (2026-10-13) `_message_broker` no longer exists, and later issues added more fields; `Agent._RUNTIME_ONLY_FIELDS` is the current list.*
-  `__getstate__` **probes every remaining field for picklability**: `config` as a whole; every `_HandlerRecord.handler` in `__topic_handlers` individually. On failure, raises `TypeError` naming the offending topic (or `Agent.config`) and suggests moving the handler / callback into `on_activate()`. **Fail-fast** — no silent omission.
- `__setstate__` reinstates every runtime-only field fresh: new `threading.RLock` × 2, `None` for `_broker` / `_dispatcher` / `_agent_worker` / `_message_broker`, empty `{}` for `_children` / `_parents`. *Since issue #75, `_dispatcher_init_lock` is rebuilt as a `Lock`, as in `__init__`, and `_message_broker` is gone.* The RFC-006 / RFC-007 `_HandlerRecord` ownership shape survives pickle; only the guarding lock is rebuilt.

**ProcessWorker lifecycle** (`src/agentflow/core/agent_worker.py`):

- New `WorkerState(Enum)`: `NEW → STARTING → RUNNING → STOPPING → STOPPED` (or `START_FAILED` on start error). All transitions under `_state_lock: RLock`. Read-only `state` / `exitcode` properties.
- `start()`: single-shot state machine. Repeated `start()` on `STARTING`/`RUNNING`/`STOPPING`/`STOPPED`/`START_FAILED` raises `RuntimeError` — restart is not supported (construct a fresh worker). **`agent.config` is not mutated**: `start()` builds `child_config = dict(self.initiator_agent.config)` locally and puts the `work_queue` reference on the copy. `Process(daemon=False)`.
- `_cleanup_after_start_failure()`: bounded rollback — `terminate + join(1s)`, `kill + join(1s)` if still alive; queue `close + join_thread`; all in best-effort swallowers. Sets `work_process = None`, `work_queue = None`, state `START_FAILED`.
- `stop(graceful_timeout_s=5.0, terminate_timeout_s=2.0, kill_timeout_s=1.0) -> Optional[int]`: **bounded escalation ladder** — cooperative `terminate` via queue → `join(graceful)` → `Process.terminate()` → `join(terminate)` → `Process.kill()` → `join(kill)`. Total wall time ≤ `graceful + terminate + kill = 8.0s` at defaults. State-dispatch:
  - `NEW` → **no-op, state stays `NEW`, subsequent `start()` still allowed** (implementation refinement of RFC-008 §7.12).
  - `START_FAILED` → no-op (resources already cleaned).
  - `STOPPED` → cached-exitcode replay (idempotent, §7.11).
  - `STOPPING` → concurrent caller waits on `_stop_complete_event` and returns the same `_exitcode` (RFC-004 pattern).
  - `STARTING` → `RuntimeError`.
  - `RUNNING` → transitions to `STOPPING`, runs escalation, caches `_exitcode = proc.exitcode`, queue cleanup, `finally` sets `STOPPED` and signals `_stop_complete_event` so waiters unblock even if the body raised.
- `exitcode` property: `None` before `stop()`; cached `Optional[int]` after.

### Parent-child contract (R-06.4, documented architectural constraint)

- Under `CONCURRENCY_TYPE='process'`, the **parent-side `Agent` instance is a lifecycle controller stub**. Its role is to orchestrate `start()` / `terminate()` / observation of `is_active()` / `worker.exitcode`.
- Effective runtime state — `_broker`, `_dispatcher`, `__topic_handlers` dispatch — lives in the **child** process. The parent-side `Agent`'s corresponding fields stay at their `__init__` values (`None` / `{}`).
- Parent-side calls to `Agent.publish` / `subscribe` / `publish_sync` are **not proxied** to the child. They operate on the empty parent-side state and produce no broker traffic (`_broker is None`; publish is a silent no-op that logs an error per RFC-002).
- Callers that need to interact with the running child Agent must connect to the same broker (from the same or a different process) using a **separate Agent instance** — or wait for a future RFC that introduces a transparent parent-side proxy / IPC layer.

### Pickle contract (R-06.1)

- Runtime-only fields (`_handlers_lock`, `_dispatcher_init_lock`, `_dispatcher`, `_broker`, `_agent_worker`, `_message_broker` *(removed in #75)*, `_children`, `_parents`) are **excluded** from `__getstate__` and reinstated fresh in `__setstate__`.
- `_children` / `_parents` are rebuilt as empty `{}` in the child. Populated by broker callbacks after the child's `_activate` runs.
- Non-picklable handler in `__topic_handlers` → `TypeError` at `start()` naming the offending topic.
- Non-picklable value in `config` → `TypeError` at `start()` naming `Agent.config`.
- Both errors carry a suggestion to **register the handler / bind the callback inside `on_activate()`** (which runs in the child, avoiding the pickle boundary).
- RFC-006 / RFC-007 ownership model — `_HandlerRecord(owner_type, handler)` — survives pickle unchanged; only the guarding `_handlers_lock` is rebuilt fresh in the child.

### Shutdown ladder (R-06.2)

- **Step 1** — cooperative terminate: `send_data('terminate')` on the child's work queue.
- **Step 2** — `join(graceful_timeout_s=5.0)`.
- **Step 3** — if still alive: `Process.terminate()` (SIGTERM on POSIX / TerminateProcess on Windows).
- **Step 4** — `join(terminate_timeout_s=2.0)`.
- **Step 5** — if still alive: `Process.kill()` (SIGKILL / TerminateProcess with force).
- **Step 6** — `join(kill_timeout_s=1.0)`. If still alive after this, log ERROR and abandon (potential zombie).
- Total wall time strictly bounded by `graceful + terminate + kill = 8.0s` at defaults; per-call configurable.
- **Idempotence**: `STOPPED` state → cached-exitcode replay.
- **Concurrent callers**: only the first caller executes the escalation; others block on `_stop_complete_event` and return the same cached exitcode. Verified via `test_concurrent_stop_all_callers_return_same_result_single_escalation` (5 threads through a `threading.Barrier`).
- **No orphan process**: verified via `os.kill(pid, 0) → ProcessLookupError` in `test_no_orphan_process_after_stop`.

### Runtime verification (as of 2026-07-28)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/`
- RFC-008 dedicated file `tests/unit/core/test_process_worker_lifecycle.py` — **33 passed** in ~14 s (categories A pickle × 8, B state-machine × 5, C real-spawn × 3, D restart guards × 2, E escalation × 3, F concurrent × 2, G start-failure × 3, H observability × 2, I parent-child × 1, J baseline × 4).
- Full combined regression: **289 passed, 0 failed, 0 xfailed(strict-pass), 2 xfailed** in ~26 s.
- 2 xfails preserved from RFC-007 (correlation ID / multi-handler fan-out — deferred).
- R-02 (27), R-03 (48), R-04 (33), R-05 (21), R-13 (46), RFC-006 same-API (21), RFC-007 (19) — combined 215 tests pass **unchanged**. No regression from adding `__getstate__` / `__setstate__` on Agent or from rewriting `ProcessWorker`.

### Observable behavioural changes

Four narrow, all in the correctness / bounded-shutdown direction:

1. `ProcessWorker.start()` now **actually functions** end-to-end. Previously it raised at pickle time in every configuration; now a minimal Agent with `broker_type='empty'` (or an equivalent picklable broker config) spawns a live child that runs `_activate` and terminates cleanly on `stop()`.
2. `ProcessWorker.stop()` return type widened from `None` to `Optional[int]` — callers who ignored the return still ignore it; callers can now observe the child's exit code without a new API.
3. Lambda / closure handlers on `Agent.subscribe` before `start_process()` **now fail-fast** with a `TypeError` naming the offending topic. Previously they blocked at pickle in ProcessWorker.start with a generic `TypeError: cannot pickle '_thread.RLock' object`.
4. `Agent.config` is **no longer mutated** by `ProcessWorker.start()` — the `work_queue` reference is added to a shallow copy shipped to the child. Callers who inspected `agent.config` post-start would previously find a stray `work_queue` key; now they do not.

### Known issues NOT resolved by this fix (tracked separately)

- **R-06.3 heartbeat / watchdog / automatic restart** — no liveness monitoring; a dead child is only observable via post-hoc `stop()` + `exitcode`. Deferred to a future RFC.
- **Child exception forwarding** — parent observes only exit code; child-side handler exceptions are not marshalled back over an IPC channel. Deferred.
- **Transparent parent-side `publish` / `subscribe` proxy** — parent-side calls remain no-op / silent-log per R-08. A cross-process proxy would require IPC on every message. Out of RFC-008 scope; documented architectural constraint (R-06.4).
- **`ProcessDispatcher`** — a dispatcher purpose-built for cross-process work. Deferred (RFC-004 Appendix C).
- **`ThreadWorker.stop` bounded shutdown** — RFC-008 explicitly scoped to `ProcessWorker`; `ThreadWorker.stop` still uses blocking `join()` (R-10 partial residual). Deferred.
- **R-01** — `BinaryParcel.pickle.loads` on wire bytes.
- **R-07** — handler `BaseException` handling.
- **R-08** — parent-side `publish` silent failure (documented via R-06.4).

---

## R-07 — Handler exceptions kill their per-message thread silently

- **Severity**: High
- **Category**: Fault Isolation
- **File / Function / Line**: `src/agentflow/core/agent.py:558–560` and 545–553
- **Evidence**: `except Exception as ex: logger.exception(ex)` catches only `Exception`. `BaseException` subclasses (`KeyboardInterrupt`, `SystemExit`, `MemoryError`) are not caught.
- **Trigger**: Handler raises `KeyboardInterrupt`, `SystemExit`, or an OS-level fatal condition.
- **Impact**: Thread dies without notice; agent continues serving other traffic but the task is lost; parent is not informed.
- **Confidence**: Medium
- **Recommended verification test**: Force handler to raise each BaseException subclass; observe whether agent process reports and how.

---

## R-08 — Parent-process `publish` silently fails in process mode

- **Severity**: High
- **Category**: Correctness / Observability
- **File / Function / Line**:
  - `src/agentflow/core/agent.py:305–314` `Agent.publish` reads `self._broker`.
  - `src/agentflow/core/agent.py:193` — `_broker` is assigned only inside `__activating`, which runs inside the worker context.
  - `src/agentflow/core/agent.py:76` forces default `CONCURRENCY_TYPE='process'`.
- **Trigger**: Any code that holds a reference to an `Agent` in the parent process and calls `agent.publish(...)`, or reads `agent._children`.
- **Impact**: Publish emits `logger.error("Cannot publish: _broker is None.")` and returns `None`. Caller cannot detect the failure. `agent._children` returns empty in parent even after children register.
- **Confidence**: High
- **Recommended verification test**: Start an agent with process mode, call `agent.publish('test', 'x')` from the main thread of the parent, and observe with a second subscribed agent that no message arrives.
- **Partially resolved 2026-10-13 (issue #9, roadmap P0-5: warnings only):**
  - Agent's docstring describes the controller contract.
  - On the controller, `publish`, `publish_sync`, `subscribe`, `unsubscribe`, `start_interval_loop` and the data API warn (`RuntimeWarning`).
  - `start()` in the default process mode warns that the default will become `'thread'` (`FutureWarning`).
  - Unpicklable attributes are named in a note on the original exception when the start fails, and `start_thread()` then works on the same object.
  - `unsubscribe` and `start_interval_loop` warn on the controller too.
  - Verified by `tests/unit/core/test_process_controller.py`.
  - **Still open (P1-5):** refusing these calls, and switching the default mode.

---

## R-09 — Topic construction from `Agent.name` without sanitization; naming collisions

- **Status**: **PARTIALLY RESOLVED** (2026-10-11, issue #38). Parent-to-child messages no longer reach same-name replicas or grandchildren; see [Parent-to-child addressing](#parent-to-child-addressing-2026-10-11-issue-38). Name validation (`+`, `#`, `$`), an explicit `parent=` and a prefixed, `/`-separated control namespace (holon v2, roadmap P2-7) remain **Open**.
- **Severity**: High
- **Category**: Security / Correctness
- **File / Function / Line**:
  - `src/agentflow/core/agent.py:316–319` `__generate_return_topic` uses `/` as separator.
  - `src/agentflow/core/agent.py:353` `subscribe` passes the topic to the broker unchanged.
  - `src/agentflow/core/agent.py:519–526` build topics from `self.name` and `self.parent_name`.
- **Trigger**:
  - A user names an agent `foo+bar`, `foo#`, `foo/bar` → MQTT wildcard semantics kick in.
  - Two independently constructed agents share a name → they receive each other's parent/child messages (design confirmed by `unit_test/test_parents_children_count.py`, which uses this to have two `AgentB` share `'bbb.aaa'`).
- **Impact**: Message cross-delivery to unintended agents; unauthorised message reception if names collide across security domains.
- **Confidence**: High (collision is by design). For `+ # /` wildcard interpretation, Confidence: Medium — depends on paho behaviour but consistent with the MQTT spec.
- **Recommended verification test**: Construct two agents with the same name in a shared broker; observe whether both receive `register_child` events. Try a name containing `+` and observe subscription behaviour.

### Parent-to-child addressing (2026-10-11, issue #38)

**Problem.** `to_child.{X}` meant two things: a parent named X broadcasting to its own children, and a message addressed by name to the agents named X (`_notify_children(target_child_name=X)`). Every agent named X listened on it for the second meaning, and every child of an X listened on it for the first. As a result:

- A mid-tier replica `b.a` took its same-name sibling's broadcast to that sibling's children as coming from its own parent, so one replica's `terminate` stopped every other replica.
- A message addressed by name to `b.a` (from its parent `a`) also reached `b.a`'s children, `c.b.a`, as if `b.a` had sent it.

**Change** (`src/agentflow/core/agent.py`):

- Every parent-to-child control message now carries the sender's name, `parent_name`. This covers `_notify_children` broadcasts, `_notify_child` unicasts (including `register_parent`) and `parent_online`.
- `_handle_parents` drops a message whose `parent_name` differs from the receiver's own `parent_name`. It neither acts on it nor passes it to `on_parents_message`.
- Messages without the field, from senders that predate this change, are still accepted.

**Compatibility.**

- The control payload gains one optional key; topics and the other keys are unchanged.
- Pre-change receivers ignore the key, but `on_parents_message` hooks will see it.
- In a mixed fleet, a pre-change replica's broadcast can still stop a post-change replica. The fix is complete once every agent sharing a name runs the new version.
- `_notify_children(target_child_name=...)` now reaches only agents whose parent has the sender's name. It can no longer address grandchildren directly; nothing in the repo or downstream does.

**Verification.** `tests/unit/core/test_holon_addressing.py` (FakeBus) covers:

- replica terminate isolation, and the parent's terminate still reaching every replica;
- no sibling broadcast in `on_parents_message`;
- no name-addressed message reaching grandchildren;
- the sender name present on every parent message;
- legacy messages accepted.

`tests/wire/test_holon_terminate_wire.py` adds replica isolation over real MqttBroker clients.

---

## R-10 — `Worker.stop()` uses `join()` without timeout

- **Status**: **RESOLVED** (2026-07-28) — ProcessWorker via [RFC-008](../rfc/RFC-008-process-worker-lifecycle.md); ThreadWorker via [RFC-009](../rfc/RFC-009-thread-worker-lifecycle.md). Both worker strategies now have bounded shutdown paths. `Agent.terminate()` returns in bounded time regardless of handler / worker wedging. The broker-level wedged `stop()` residual was subsequently closed by RFC-010 (R-10.4). The non-daemon interpreter-exit residual under `STOP_TIMEOUT` (R-10.5) is now **Partially Resolved / Operationally Mitigated** by [RFC-013](../rfc/RFC-013-thread-worker-process-exit-policy.md) (2026-08-03) — observable and diagnosable in-process, with hard containment delegated to ProcessWorker or an external supervisor; it is deliberately not marked fully Resolved.
- **Severity**: High
- **Category**: Fault Isolation / Resource
- **File / Function / Line** (historical):
  - `src/agentflow/core/agent_worker.py:75` `ProcessWorker.stop` (pre-RFC-008)
  - `src/agentflow/core/agent_worker.py:110` `ThreadWorker.stop` (pre-RFC-009)
- **Evidence** (historical):
  - `ProcessWorker.stop`: `self.work_process.join()` with no timeout after `send_data('terminate')` — a wedged child blocked the caller forever.
  - `ThreadWorker.stop`: `self.work_thread.join()` with no timeout after `send_data('terminate')` — a wedged worker thread blocked the caller forever. In particular, a wedged `broker.stop()` inside the worker thread's `__deactivating` never returned, and the `join()` waited indefinitely.
- **Trigger** (historical): Any handler that blocks; any broker whose `stop()` blocks; any deployment that constructs a `ProcessWorker` or `ThreadWorker` without a cooperative-terminate path.
- **Impact** (historical): `Agent.terminate()` blocks its caller forever — every deployment that treated `terminate()` as fire-and-forget cleanup could not shut down gracefully.
- **Confidence at discovery**: High.
- **Recommended verification test** (was): Register an `on_message` handler that runs `while True: pass`; publish one message; call `agent.terminate()`; assert it returns within N seconds. Both ProcessWorker (RFC-008) and ThreadWorker (RFC-009) test suites now cover the equivalent bounded-return assertion.

### Sub-risk breakdown

| ID | Sub-risk | Status |
|---|---|---|
| **R-10.1** | `ProcessWorker.stop` unbounded `Process.join()` — wedged child blocks caller forever | **RESOLVED** (RFC-008) — bounded escalation `send terminate → join(graceful) → terminate() → join → kill() → join`, total ≤ 8s at defaults |
| **R-10.2** | `ThreadWorker.stop` unbounded `Thread.join()` — wedged worker thread blocks caller forever | **RESOLVED** (RFC-009) — bounded cooperative `join(graceful_timeout_s)`, `stop() -> bool`, wedged → `STOP_TIMEOUT` state, retriable |
| **R-10.3** | `Agent.terminate()` unbounded wait chained through worker.stop | **RESOLVED** (RFC-008 + RFC-009) — bounded by `dispatcher.shutdown_timeout_s + worker.graceful_timeout_s` (≈ 10s at defaults); logs WARNING on worker timeout; never raises |
| **R-10.4** | `broker.stop()` itself wedges (root cause of R-10.2 trigger) | **RESOLVED** (RFC-010) — daemon helper-thread wrapper, `bool` return, `STOP_TIMEOUT` + `STOP_FAILED` states, single-helper retry, callback fencing |
| **R-10.5** | Non-daemon worker thread in `STOP_TIMEOUT` blocks Python interpreter shutdown | **PARTIALLY RESOLVED / OPERATIONALLY MITIGATED** (RFC-013, 2026-08-03) — observability + diagnostics + operator guidance shipped; hard containment remains a supervisor responsibility. Detection **Resolved** (`requires_process_restart` + `thread_alive` / `thread_daemon` / `worker_thread_ident` properties, `Agent.terminate` ERROR path); in-process forced thread termination **Not supported by design** (daemon flip / `os._exit` / ctypes async cancellation all rejected — RFC-013 §5 B/F/J); operational containment **Supported** via ProcessWorker or an external supervisor. `daemon=False` still preserved by design to avoid mid-`__deactivating` corruption. RFC-010 §7.13 / RFC-011 §0 confirm both broker helpers are `daemon=True` (helpers alone do not block exit); the residual is worker-side. **Deliberately NOT marked fully Resolved.** See "Resolution (R-10.5)" below |
| **R-10.6** | `MqttBroker.start()` unbounded on `client.connect` / `client.loop_start` (paho lifecycle synchronous with no timeout wrapper); wait=True timeout only bounds `_connected_evt.wait`; failed-start rollback leaks; late callback after failure pollutes state; concurrent start callers each call paho; cross-round callback contamination via same-instance retry | **RESOLVED** (RFC-011) — daemon startup helper, single monotonic deadline covers helper + callback wait, `START_TIMEOUT` state, terminal-instance contract (no same-instance retry), bounded rollback via `_run_client_shutdown_primitive`, `_transition_to_start_failure` sets `_stopping=True` for immediate RFC-010 fencing, concurrent-start coordination via `_start_complete_event` |
| **R-10.7** | `MqttBroker.publish()` bare passthrough of `client.publish` — never inspects `MessageInfo.rc`, never validates result shape, never gates on lifecycle state. `rc=NO_CONN` / `QUEUE_SIZE` / `PROTOCOL` / unknown-nonzero silently swallowed; `None` / arbitrary result passed through; publish reaches paho from NEW / STARTING / STOPPED / all terminal states; `_publish_or_raise` breaks RFC-002 fast-fail contract for rc failures; `publish_sync` waits full timeout for a response that never arrives (verified elapsed ≥ 0.19s vs 0.2s bound) | **RESOLVED** (RFC-012) — `MqttPublishReason` enum + `MqttPublishError(RuntimeError)` with 7 structured fields; pre-call state gate (stopping > state > connected priority); `_normalise_publish_result` for v1 tuple / v2 MessageInfo / rc-mid coercion; `rc != MQTT_ERR_SUCCESS` fast-fail; unsupported shape raises with `__cause__` preservation; `Agent.publish` unchanged (fire-and-forget catches via `except Exception`); `publish_sync` restored to RFC-002 fast-fail (< 50 ms elapsed on rc failure). Publish-vs-stop full linearisation deferred to a future "operation barrier" RFC (documented residual race). |

### Resolution (R-10.1)

- **Resolved on**: 2026-07-27 — see [RFC-008 ProcessWorker lifecycle](../rfc/RFC-008-process-worker-lifecycle.md) (Implemented 2026-07-28).
- **Scope**: bounded shutdown escalation ladder with SIGTERM / SIGKILL fallback; `WorkerState` state machine; concurrent-stop coordination via `_stop_complete_event`; cached exitcode.
- Detailed runtime evidence + observable behavioural changes are captured under [R-06](#r-06--process-mode-pickling-of-agent--processworker-lifecycle) above (R-06 and R-10.1 share the same RFC-008 fix).

### Resolution (R-10.2 + R-10.3)

- **Resolved on**: 2026-07-28 — see [RFC-009 ThreadWorker lifecycle](../rfc/RFC-009-thread-worker-lifecycle.md) (Implemented).

**Final implementation** (RFC-009 first-phase scope):

**WorkerState** (`src/agentflow/core/agent_worker.py`) — the RFC-008 enum extended with two ThreadWorker-only members:

- `STOP_TIMEOUT` — cooperative stop deadline expired; thread still alive; retriable via a subsequent `stop()`.
- `FAILED` — `_activate` raised an `Exception` (not `BaseException`); captured into `last_exception`; thread ended.

`ProcessWorker` never enters either state (it has SIGKILL and exitcode).

**ThreadWorker rewrite** (`src/agentflow/core/agent_worker.py`):

- Full state machine `NEW → STARTING → RUNNING → STOPPING → STOPPED / STOP_TIMEOUT / FAILED / START_FAILED`, protected by `_state_lock: threading.RLock`.
- `stop(graceful_timeout_s=5.0) -> bool` — cooperative send `'terminate'` → `join(graceful_timeout_s)` → under lock: alive → `STOP_TIMEOUT + False`; dead + `last_exception` → `FAILED + True`; dead → `STOPPED + True`. `finally` unconditionally sets `_stop_complete_event` so concurrent waiters never hang.
- **Concurrent stop waiter is bounded**: waits `graceful_timeout_s + 0.1s` coordination margin; on event timeout, reads `Thread.is_alive()` and returns `not alive` with WARNING log. **No `Event.wait()` without timeout anywhere in `stop()`**.
- **Thread reference retained on `STOP_TIMEOUT`** — `is_working()` continues to reflect real `Thread.is_alive()`; retry `stop()` re-joins the same thread with a fresh budget.
- New read-only properties: `state: WorkerState`, `last_exception: Optional[BaseException]`.
- `_run_target` wrapper catches **`Exception` only** (RFC-009 §7.11) — `BaseException` propagates and dies without state update (documented limitation, see R-10 residuals below).
- `stop()` before `start()` is a no-op returning `True`, state stays `NEW` — subsequent `start()` is allowed.
- Repeated `start()` from any non-`NEW` state raises `RuntimeError` (closes the pre-RFC-009 silent orphan-thread leak).
- `agent.config['work_queue']` in-place mutation preserved (§7.15) — shared-instance model is thread mode's contract.

**Agent.terminate** (`src/agentflow/core/agent.py`):

- Public signature unchanged; never-raise contract preserved.
- Calls `dispatcher.stop()` before `worker.stop()` (RFC-004 order preserved).
- `dispatcher.stop()` wrapped in `try/except Exception` — broken dispatcher does not block worker cleanup.
- `worker.stop()` wrapped in `try/except Exception` — misbehaving worker `.stop()` never propagates.
- Observes `worker.stop()` return value: **`False` → WARNING** with `state`, `work_thread`, and the daemon interpreter-exit caveat; `True` / `None` (legacy `FakeWorker`) → silent.
- Docstring explicitly states: bounded return of `terminate()` only guarantees this method returns; if worker ended at `STOP_TIMEOUT` and `daemon=False`, Python interpreter shutdown may still block on it.

### Stop contract summary

| Trigger | ProcessWorker (RFC-008) | ThreadWorker (RFC-009) |
|---|---|---|
| Cooperative | `send terminate` via mp Queue | `send terminate` via threading Queue |
| Escalation | SIGTERM → SIGKILL (bounded per-step) | **None** — no safe forced-cancel (see R-10.4 / §5 Option E rejected) |
| Timeout return | `Optional[int]` exitcode (cached) | `bool` — `False` on wedge |
| Timeout state | `STOPPED` (always reachable via SIGKILL) | `STOP_TIMEOUT` (thread still alive; retriable) |
| Restart | Not supported | Not supported |
| Concurrent stop | `_stop_complete_event.wait()` — bounded by underlying escalation | `_stop_complete_event.wait(graceful_timeout_s + 0.1)` — bounded coordination margin |
| Config-share | Copy (`child_config = dict(agent.config)`) | Share (in-place mutation of `agent.config`) |
| Daemon | `daemon=False` | `daemon=False` |
| Force-kill primitive | `Process.kill()` | **None** — Python threads cannot be safely cancelled |

### Runtime verification (as of 2026-07-28)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
- RFC-009 dedicated file `tests/unit/core/test_thread_worker_lifecycle.py` — **35 passed** in ~6 s.
- RFC-008 file `tests/unit/core/test_process_worker_lifecycle.py` — **33 passed** unchanged.
- Full combined regression: **324 passed, 0 failed, 0 xfailed(strict-pass), 2 xfailed** in ~34 s.
- 2 xfails preserved from RFC-007 (correlation ID / multi-handler fan-out — deferred).
- Zero regression across R-02 (27) / R-03 (48) / R-04 (33) / R-05 (21) / R-13 (46) / RFC-006 (21) / RFC-007 (19) / RFC-008 (33) — combined **248 tests pass unchanged**.

### Observable behavioural changes

Four narrow, all in the bounded-shutdown / safety direction:

1. `ThreadWorker.stop()` now returns `bool` (was `None`). Return-type widening is source-compatible; no in-tree caller inspected the old return value.
2. `ThreadWorker.stop()` before `start()` is now a no-op returning `True` (was `AttributeError`). Fixes an unintended bug.
3. `ThreadWorker.start()` from any non-`NEW` state now raises `RuntimeError` (was silent rebind). Closes the orphan-thread leak.
4. `Agent.terminate()` now logs a WARNING when `worker.stop()` returns `False`; it did not do so before because the old `stop()` returned `None`. Signature unchanged, never-raise contract unchanged.

### Known residuals NOT resolved by RFC-009

- ~~**R-10.4 broker.stop() itself wedges**~~ — **RESOLVED 2026-07-28 (RFC-010)**. See "Resolution (R-10.4)" below.
- **R-10.5 non-daemon interpreter-exit blocking** — a `STOP_TIMEOUT` worker leaves a live non-daemon thread; Python interpreter shutdown will still block on it. RFC-009 §7.13 keeps `daemon=False` on purpose (daemonising would trade a visible hang for silent mid-`__deactivating` corruption). Documented in `ThreadWorker` docstring, `stop()` docstring, `Agent.terminate` docstring, and every WARNING log emitted by the timeout path. **RFC-010 does NOT resolve this** — the broker helper thread is `daemon=True` (so helper alone does not block exit), but the worker thread waiting on `broker.stop()` still does. **Update (2026-08-03)**: the in-process blocking behaviour is unchanged and permanent, but the condition is now observable and diagnosable via RFC-013 — see "Resolution (R-10.5)" below.
- **`BaseException` observability** — `_run_target` catches `Exception` only (RFC-009 §7.11); a `KeyboardInterrupt` / `SystemExit` / `GeneratorExit` from `_activate` leaves state unchanged and, after `stop()`, gets marked `STOPPED` — masking the crash. A signal-based cleanup layer or a separate tracker would be needed to observe this. Deferred. (RFC-010 fixed the equivalent broker-side variant via `STOP_FAILED` — worker-side parity is future work.)
- **Heartbeat / watchdog / automatic restart** — RFC-009 Out-of-scope (parity with RFC-008).
- **Config-key surface** for `graceful_timeout_s` — deferred; method-arg only in first-phase.
- **Lifecycle metrics** on `ThreadWorker` — deferred; parity with RFC-008 §7.18.

### Resolution (R-10.4)

- **Resolved on**: 2026-07-28 — see [RFC-010 Broker bounded shutdown](../rfc/RFC-010-broker-bounded-shutdown.md) (Implemented).

**Final implementation** (RFC-010 first-phase scope):

**WorkerState extension** (`src/agentflow/core/agent_worker.py`) — one new member added to the RFC-008 / RFC-009 enum:

- `STOP_FAILED` — MqttBroker-only. Helper thread exited abnormally without setting the completed-normally marker (e.g. `BaseException` propagated out of paho). Terminal; retry via `stop()` replays cached `False`.

**MqttBroker rewrite** (`src/agentflow/broker/mqtt_broker.py`):

- Full state machine `NEW → STARTING → RUNNING → STOPPING → STOPPED / STOP_TIMEOUT / STOP_FAILED / START_FAILED`, protected by the existing `_state_lock`.
- New read-only properties: `state`, `last_stop_exception`.
- `stop(graceful_timeout_s=5.0) -> bool` — cooperative bounded shutdown via a `daemon=True` helper thread that runs `disconnect + loop_stop` with per-call `except Exception` isolation. `join(graceful_timeout_s)` in the caller; under lock: alive → `STOP_TIMEOUT + False`; dead + `_stop_helper_completed_normally=True` → `STOPPED + True`; dead + not-normally-completed → `STOP_FAILED + False`. `finally` unconditionally sets `_stop_complete_event` so waiters never hang.
- **Single-helper retry (RFC-010 modification 1)**: same MqttBroker lifecycle → at most ONE helper thread → at most ONE (`disconnect + loop_stop`) pair to paho. `STOP_TIMEOUT` retry re-joins the SAME helper; does not spawn a new one; does not re-issue paho calls.
- **Concurrent stop coordination**: `_stop_complete_event.wait(graceful_timeout_s + 0.1s)` — coordination margin bounded; on event timeout, reads `helper.is_alive()` and returns `not alive` with WARNING log. No bare `.wait()` anywhere.
- **`STARTING.stop()` raises `RuntimeError`** (first-phase) — avoids disconnect/loop_stop on a half-initialised client.
- **State cleanup at stop linearization** — flipping `_stopping=True` at the RUNNING → STOPPING transition is accompanied by immediate `_connected=False`, `_connect_ok=False`, `_connected_evt.clear()` in the same lock section (RFC-010 §G modification 4).
- **Full callback fencing** (RFC-010 §F modification 4):
  - `_on_message` — silent drop when `_stopping`; notifier NOT invoked.
  - `_on_connect(rc=0)` — entire body gated; skip → no `_connect_ok` write, no `_connected=True`, no state transition, no recovery, no notifier call, no `_connected_evt.set()`.
  - `_on_connect(rc!=0)` — also gated: skip → no writes.
  - `_on_disconnect` — unchanged (RFC-005): still updates `_connected=False` + `_last_disconnect_was_planned` diagnostics; does NOT touch `_stopping`; does NOT trigger recovery.
- **Exception isolation** (RFC-010 §7.8-§7.9):
  - `disconnect` `Exception` does NOT prevent `loop_stop` (resource-leak fix vs the pre-RFC-010 behaviour).
  - First captured `Exception` retained in `_last_stop_exception` (earlier is more diagnostic).
  - `BaseException` propagates; helper dies with `completed_normally=False`; state → `STOP_FAILED` (not `STOPPED`).

**Agent.__deactivating** (`src/agentflow/core/agent.py`):

- `Agent.terminate` signature and behaviour **unchanged**; never-raise contract preserved.
- `__deactivating` observes `broker.stop()`'s new `bool` return:
  - `False` → log WARNING with `state`, `last_stop_exception`, and daemon interpreter-exit caveat.
  - `True` → silent.
  - `None` (legacy brokers) → treated as success via `stopped is False` guard.
- Wraps `broker.stop()` in `try/except Exception` — misbehaving broker `.stop()` never propagates.

### Stop contract summary (updated for RFC-010)

| Trigger | ProcessWorker (RFC-008) | ThreadWorker (RFC-009) | MqttBroker (RFC-010) |
|---|---|---|---|
| Cooperative | mp Queue `terminate` | threading Queue `terminate` | paho `disconnect` + `loop_stop` on daemon helper |
| Escalation | SIGTERM → SIGKILL | none (Python threads not cancellable) | none (helper is contained; caller returns bounded) |
| Timeout return | `Optional[int]` exitcode | `bool` | `bool` |
| Timeout state | `STOPPED` (SIGKILL) | `STOP_TIMEOUT` (retriable) | `STOP_TIMEOUT` (retriable — same helper re-joined) |
| Abnormal exit | (n/a — process exit code covers) | `FAILED` (Exception captured) | `STOP_FAILED` (BaseException / abnormal helper exit) |
| Restart | Not supported | Not supported | Not supported |
| Concurrent stop | `_stop_complete_event.wait()` | `_stop_complete_event.wait(t + 0.1)` | `_stop_complete_event.wait(t + 0.1)` |
| Daemon | `daemon=False` | `daemon=False` | helper `daemon=True` |
| Force-kill primitive | `Process.kill()` | none | none |
| Interpreter-exit blocking risk | none (SIGKILL) | **YES** (R-10.5) | helper OK; worker still R-10.5 |
| Restart-required observability (RFC-013) | n/a — no `STOP_TIMEOUT` state | `requires_process_restart` + `thread_alive` / `thread_daemon` / `worker_thread_ident`; `Agent.terminate` ERROR | n/a — broker layer unchanged by RFC-013 |

### Runtime verification (as of 2026-07-28)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
- RFC-010 dedicated file `tests/unit/test_mqtt_broker_shutdown.py` — **53 passed** in ~2 s.
- `tests/unit/test_mqtt_broker_reconnect.py` — **48 passed** unchanged (2 tests refactored to prime broker to RUNNING before stop; RFC-005 semantics preserved).
- `tests/unit/core/test_thread_worker_lifecycle.py` — **35 passed** unchanged (RFC-009 preserved).
- `tests/unit/core/test_process_worker_lifecycle.py` — **33 passed** unchanged (RFC-008 preserved).
- Full combined regression: **377 passed, 0 failed, 0 xfailed(strict-pass), 2 xfailed** in ~34 s.
- 2 xfails preserved from RFC-007 (correlation ID / multi-handler fan-out — deferred).
- Zero regression across R-02 (27) / R-03 (48) / R-04 (33) / R-05 (21) / R-13 (46) / RFC-006 (21) / RFC-007 (19) / RFC-008 (33) / RFC-009 (35) — combined **283 tests pass unchanged**.

### Observable behavioural changes

Four narrow, all in the bounded-shutdown / safety direction:

1. `MqttBroker.stop()` now returns `bool` (was `None`). Return-type widening is source-compatible; no in-tree caller (except `Agent.__deactivating`, which was updated) inspected the old return value.
2. `MqttBroker._on_message` after `stop()` is now a silent drop (was: still forwarded to notifier). Bug fix — no in-tree caller depends on late delivery.
3. `MqttBroker._on_connect(rc=0)` after `stop()` no longer writes `_connect_ok=True` and no longer sets `_connected_evt`. Bug fix — no in-tree caller reads either post-stop.
4. `Agent.__deactivating` now logs a WARNING when `broker.stop()` returns `False`. Signature unchanged, never-raise contract unchanged.

### Known residuals NOT resolved by RFC-010

- **R-10.5 non-daemon interpreter-exit blocking** (see above) — was OPEN / Documented at RFC-010 time; **Partially Resolved / Operationally Mitigated** by RFC-013 (2026-08-03), see "Resolution (R-10.5)" below.
- ~~**`MqttBroker.start()` / `client.connect()` bounded lifecycle**~~ — **RESOLVED 2026-07-29 (RFC-011)** as R-10.6. See "Resolution (R-10.6)" below.
- **`MessageBroker` ABC timeout contract** — RFC-010 §7.16 / RFC-011 §7.16 explicitly keep the ABC as `stop(self, options)` / `start(self, options)`; unifying across `EmptyBroker` / third-party subclasses requires a separate RFC.
- **`STARTING.stop()` coordination** — first-phase raises `RuntimeError`; deferred (both RFC-010 mod 3 and RFC-011 §7.19).
- **Other broker implementations** (`RedisBroker`, `RosBroker`, `DdsBroker`) — R-22 flagged as unregistered / broken; not in RFC-010 / RFC-011 blast radius.
- **Reconnect policy / offline publish queue / broker clustering / failover** — RFC-005 owns reconnect; rest are deferred.
- **Publish result observability** — paho `MessageInfo (rc/mid)` still discarded (RFC-002 residual).
- **Paho helper resource completion guarantee** — a wedged paho socket may keep the helper alive even after `stop()` returns; helper is daemonised so it does not block interpreter exit, but the socket / file descriptor is not force-closed.

### Resolution (R-10.6)

- **Resolved on**: 2026-07-29 — see [RFC-011 MqttBroker bounded startup](../rfc/RFC-011-mqtt-broker-bounded-startup.md) (Implemented).

**Final implementation** (RFC-011 first-phase scope):

**WorkerState extension** (`src/agentflow/core/agent_worker.py`) — one new member:

- `START_TIMEOUT` — MqttBroker-only. Startup helper join OR `_connected_evt` callback wait exceeded `startup_timeout_s`. Terminal for `start()`; `stop()` from START_TIMEOUT runs the dedicated recovery path (bounded-waits startup helper, then runs the primitive at most once).

**MqttBroker rewrite** (`src/agentflow/broker/mqtt_broker.py`):

- Full startup state machine `NEW → STARTING → RUNNING / START_TIMEOUT / START_FAILED` (adds to RFC-010's stop-side machine).
- New read-only properties: `last_start_exception`, `start_generation` (diagnostic-only; naive integer cannot solve cross-attempt callback contamination — see RFC-011 Appendix C).
- `start(options, *, startup_timeout_s=None) -> bool` — cooperative bounded startup via a `daemon=True` helper thread that runs `connect + loop_start` with per-call `except Exception` isolation. `startup_timeout_s=None` falls back to `self._timeout` (constructor default 10.0) for backward compat. Single monotonic deadline covers helper join AND (wait=True) subsequent `_connected_evt.wait`.
- **Terminal failed-instance contract** (§7.5): any non-NEW `start()` raises `RuntimeError` WITHOUT modifying lifecycle flags. Closes the E.50 cross-round callback contamination hazard structurally (same-instance retry impossible → no "later round" callback pollution). Agent's `__activating` retry loop constructs a fresh broker via `BrokerMaker` on each iteration — fully compatible.
- **Modification 2 — no parallel helper**: startup helper timeout does NOT spawn a rollback helper. `START_TIMEOUT` transition sets `_stopping=True` (fencing), leaves helper alive, defers cleanup to a later `stop()` call. Prevents two helpers from concurrently touching the same paho client.
- **Modification 3 — concurrent waiter safety**: waiter that observes failure raises a NEW `RuntimeError from _last_start_exception` — never re-raises the exact exception instance across threads (avoids traceback / `__context__` mutation hazards).
- **Modification 4 — wait=False contract**: True ONLY means connect + loop_start were initiated (helper completed bounded); state stays STARTING until `_on_connect(rc=0)` fires.
- **Modification 5 — flag reset scope**: `_stopping=False` reset ONLY inside the NEW→STARTING lock section; non-NEW start touches no flags.
- **`_transition_to_start_failure`**: atomic transition to START_TIMEOUT / START_FAILED under `_state_lock`; sets `_stopping=True` in the SAME lock section for immediate RFC-010 fencing. Only transitions if current state is STARTING (guards against concurrent failure reason clobbering).
- **`_run_client_shutdown_primitive(rollback_timeout_s=5.0) -> bool`**: state-agnostic, coordination-free bounded client-shutdown primitive. Daemon helper runs `disconnect + loop_stop` with per-call Exception isolation; caller bounded-joins. Called by START_FAILED / callback-timeout / rc!=0 rollback (where helper is finished). Does NOT touch state or coordination events. Also does NOT overwrite failure state to STOPPED.
- **`_start_timeout_recovery(graceful_timeout_s) -> bool`**: dedicated `stop()` path when state is START_TIMEOUT. Serialised via `_start_timeout_recovery_lock` (bounded acquire) so concurrent stop callers do NOT double-run the primitive. Fast-path if `_last_start_cleanup_result` cached; otherwise bounded-join startup helper, then run primitive at most once and cache result.
- **`START_FAILED.stop()` update** (§7.19 modification 1): now reflects `_last_start_cleanup_result` — returns `False` if cleanup timed out; True otherwise. No longer blindly shortcuts True.

### Startup contract summary

| Property | Value |
|---|---|
| Signature | `start(options, *, startup_timeout_s=None) -> bool` |
| Default timeout | `self._timeout` (constructor default 10.0s) |
| Helper daemon | `daemon=True` |
| Total wall-time budget | `startup_timeout_s` (covers helper + callback wait) |
| Rollback budget | `rollback_timeout_s=5.0` (worst-case total: 15s) |
| Only NEW can start | Any other state → `RuntimeError` |
| wait=True success | Requires `_on_connect(rc=0)` within budget |
| wait=False success | connect + loop_start initiated; state stays STARTING |
| Failed instance retry | **Not supported** — construct fresh MqttBroker |
| N concurrent callers | 1 helper, 1 connect, 1 loop_start (via `_start_complete_event`) |
| Waiter exception | New `RuntimeError from _last_start_exception` — never shared instance |

### Runtime verification (as of 2026-07-29)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
- RFC-011 dedicated file `tests/unit/test_mqtt_broker_startup_bounded.py` — **74 passed** in ~15 s.
- `tests/unit/test_mqtt_broker_start.py` — **13 passed** unchanged (backward compat via `startup_timeout_s=None` fallback to `self._timeout`).
- `tests/unit/test_mqtt_broker_shutdown.py` — **53 passed** (1 test refactored — `test_B15` state assertion updated from START_FAILED to START_TIMEOUT).
- `tests/unit/test_mqtt_broker_reconnect.py` — **48 passed** unchanged.
- `tests/unit/core/test_thread_worker_lifecycle.py` — **35 passed** unchanged.
- `tests/unit/core/test_process_worker_lifecycle.py` — **33 passed** unchanged.
- Full combined regression: **451 passed, 0 failed, 0 xfailed(strict-pass), 2 xfailed** in ~49 s.
- Zero regression across RFC-001–010.

### Observable behavioural changes

Five narrow, all in the bounded-startup / correctness direction:

1. `MqttBroker.start()` now returns `bool` and accepts keyword-only `startup_timeout_s` (default None → falls back to `self._timeout`). Positional call `broker.start(opts)` still works — no in-tree breakage.
2. Non-NEW `start()` raises `RuntimeError` (was: silent re-enter paho). Closes A.7 restart-after-stop bug and D34/D35 concurrent-double-call bugs. Agent's retry constructs fresh brokers.
3. `loop_start` raise now runs the rollback primitive → `disconnect` gets called (was: TCP leak).
4. Late `_on_connect` after START_TIMEOUT / START_FAILED does NOT write `_connect_ok`, does NOT set `_connected_evt`, does NOT notify notifier. Bug fix — no in-tree caller depends on late-callback pollution.
5. `START_FAILED.stop()` now returns cached `_last_start_cleanup_result` (was: blind True). More honest; no in-tree caller relied on the blind True.

### Known residuals NOT resolved by RFC-011

- **R-10.5 non-daemon interpreter-exit blocking** — still Open at RFC-011 time. RFC-011 helper is `daemon=True` (helper alone does not block exit); but if a `ThreadWorker` work thread (`daemon=False`) is waiting on `broker.start()` and the helper wedges, the work thread stays alive and interpreter shutdown blocks. Documented in RFC-009 §H / RFC-010 §7.13 / RFC-011 §0. **Update (2026-08-03)**: RFC-013 makes this condition observable (`requires_process_restart`) and adds supervisor guidance; the blocking behaviour itself is unchanged — see "Resolution (R-10.5)" below.
- **Same-instance retry** (Option D / E) — deferred. Fresh MqttBroker per attempt is the retry story; Agent's `__activating` already does this.
- **`STARTING.stop()` mid-flight cancellation** — first-phase raises RuntimeError; deferred.
- **`MessageBroker` ABC timeout signature** — kept as `start(self, options)` (§7.16); RFC-011's tighter signature satisfies it. Unification deferred.
- **Shared shutdown primitive refactor** — RFC-010's `_run_stop_helper` still has its own inline body. RFC-011's primitive is standalone. Behaviour-preserving refactor deferred to avoid RFC-010 regression risk.
- **Fresh paho `Client` per attempt** — deferred (RFC-011 §7.5 terminal-instance contract closes the E.50 hazard structurally without needing this).
- **Startup generation callback filtering** — `_start_generation` is diagnostic-only (Appendix C); naive integer cannot filter callbacks. Deferred.
- **Config-key surface** for `startup_timeout_s` — deferred (parity with RFC-008/009/010).
- **Metrics / counters** on start lifecycle — deferred.
- ~~**Broker publish observability** (paho `MessageInfo`)~~ — **RESOLVED 2026-08-02 (RFC-012)** as R-10.7. See "Resolution (R-10.7)" below.
- **Other broker implementations** (Redis / ROS / DDS) — R-22 unregistered.

### Resolution (R-10.7)

- **Resolved on**: 2026-08-02 — see [RFC-012 MQTT publish result contract](../rfc/RFC-012-mqtt-publish-result-contract.md) (Implemented).

**Final implementation** (RFC-012 first-phase scope):

**New public symbols** in `agentflow.broker` (re-exported from `mqtt_broker.py`):

- `MqttPublishReason(Enum)` — stable short-code enum: `BROKER_NOT_RUNNING`, `BROKER_STOPPING`, `BROKER_DISCONNECTED`, `PAHO_REJECTED`, `UNSUPPORTED_RESULT`. Values are frozen for log-mining stability (RFC-012 Appendix D).
- `MqttPublishError(RuntimeError)` — dedicated exception with 7 queryable fields: `topic`, `reason` (enum), `rc`, `mid`, `state`, `result_type`, `detail`. Subclass of RuntimeError so `Agent.publish`'s existing `except Exception` catches it (RFC-002 fire-and-forget preserved).

**MqttBroker.publish rewrite** (`src/agentflow/broker/mqtt_broker.py`):

- **Pre-call state snapshot** in `_state_lock` — reads `_state`, `_stopping`, `_connected` atomically. Lock released BEFORE `client.publish()` runs (statically verified — parity with RFC-005/010/011 lock hygiene).
- **Gate priority** (RFC-012 §B modification 2):
  1. `_stopping=True` → `MqttPublishError(BROKER_STOPPING)` — HIGHEST priority (fresh stop() request wins even if state happens to still be RUNNING)
  2. `state != RUNNING` → `MqttPublishError(BROKER_NOT_RUNNING, state=<state>)`
  3. `not _connected` → `MqttPublishError(BROKER_DISCONNECTED)`
  4. else → invoke paho
- **Explicit docstring** documents that the gate is a best-effort pre-call snapshot; NOT a full linearisation barrier with stop. Concurrent stop() may flip `_stopping=True` after the snapshot but before `client.publish` runs. The paho immediate rc is the second, authoritative layer.
- After paho call: `_normalise_publish_result(topic, result)` parses:
  - v2 `MQTTMessageInfo` (any object with `.rc`): `int(result.rc)`, `int(getattr(result, 'mid', None))` if non-None
  - v1 tuple with `len >= 1`: `int(result[0])`, `int(result[1])` if available
  - Anything else: raise `MqttPublishError(UNSUPPORTED_RESULT, result_type=<type>)`
  - rc/mid coercion failures: raise `MqttPublishError(UNSUPPORTED_RESULT, detail='invalid rc'|'invalid mid')` with the original TypeError/ValueError preserved as `__cause__` via `raise ... from ex`
- `rc != MQTT_ERR_SUCCESS` → `MqttPublishError(PAHO_REJECTED, rc, mid)`.
- Success → return paho's original result unchanged (backward-compat for callers that inspect `.mid`).

**Agent side — code unchanged; behaviour restored** (RFC-012 §E):

- `Agent.publish` unchanged: `try: … except Exception:` catches `MqttPublishError` via RuntimeError → Exception; logs; returns None. RFC-002 fire-and-forget preserved byte-for-byte.
- `Agent._publish_or_raise` unchanged code: `MqttPublishError` naturally propagates from broker (no explicit re-raise needed).
- `Agent.publish_sync` unchanged code: `_publish_or_raise` raises BEFORE `event.wait(timeout)` runs → **RFC-002 fast-fail contract RESTORED** for rc failures (verified elapsed < 0.5 s vs 5 s timeout). Waiter cleanup in `finally` still runs (RFC-006/007 preserved).

### Publish state gate

| Condition | Raise | Rationale |
|---|---|---|
| `_stopping=True` (any state) | `BROKER_STOPPING` (priority 1) | Fresh stop() request wins — no publish accepted after stop() has begun |
| `state == NEW` | `BROKER_NOT_RUNNING` (state=new) | Broker never started; paho client has no callbacks bound |
| `state == STARTING` | `BROKER_NOT_RUNNING` (state=starting) | Connection not established; paho would return NO_CONN anyway |
| `state ∈ {STOPPED, STOP_TIMEOUT, STOP_FAILED}` | `BROKER_NOT_RUNNING` (state=stopped/etc) | Terminal state; publish is a caller error |
| `state ∈ {START_FAILED, START_TIMEOUT}` | `BROKER_STOPPING` (because `_stopping=True` was set by RFC-011 failure transitions) | Terminal state after failed start |
| `state == RUNNING` + `_connected=False` | `BROKER_DISCONNECTED` | Genuine transient state (post-`_on_disconnect`, pre-reconnect) |
| `state == RUNNING` + `_connected=True` + `_stopping=False` | Allowed → paho called | Only combination that reaches paho |

### Result normalization

- **v2 `MQTTMessageInfo` (any object with `.rc`)** — read `.rc` and `.mid`; success returns original object unchanged.
- **v1 tuple `(rc, mid)`** — read positional; success returns original tuple unchanged.
- **rc/mid coercion failure** — `MqttPublishError(UNSUPPORTED_RESULT, detail='invalid rc'|'invalid mid')` with `__cause__` preserved via `raise ... from`.
- **`None` / arbitrary object** — `MqttPublishError(UNSUPPORTED_RESULT, result_type=<type-name>)`.
- **Success (rc = MQTT_ERR_SUCCESS)** — returns paho's original result unchanged (backward-compat).

### MqttPublishError

**Fields** (all queryable):
- `topic: str` (required)
- `reason: MqttPublishReason` (required — enum member for identity dispatch)
- `rc: Optional[int]` (paho code; None when gate rejected before paho)
- `mid: Optional[int]` (paho message id; None when unavailable)
- `state: Optional[WorkerState]` (populated for gate-time raises)
- `result_type: Optional[str]` (populated for UNSUPPORTED_RESULT)
- `detail: Optional[str]` (populated for rc/mid coercion failure — 'invalid rc' / 'invalid mid')

**Reason short codes are stable machine-readable values** (frozen per RFC-012 Appendix D):
- `broker_not_running`, `broker_stopping`, `broker_disconnected`, `paho_rejected`, `unsupported_result`

**Message format**:
- Base fields always included: `topic=<repr>, rc=<int|None>, mid=<int|None>, reason=<code>`
- Optional context fields appended only when present, in order: `state=<state.value>`, `result_type=<type>`, `detail=<repr>`

Example:
```
MQTT publish failed: topic='sensor/data', rc=4, mid=17, reason=paho_rejected
MQTT publish failed: topic='t', rc=None, mid=None, reason=broker_not_running, state=new
MQTT publish failed: topic='t', rc=None, mid=None, reason=unsupported_result, result_type=NoneType
```

**No shared `last_publish_error` field** (RFC-012 §Appendix A / §H rejects). Each publish call gets its own exception instance; no cross-thread state hazard.

### Agent behavior

- `Agent.publish` — **unchanged** code; catches `MqttPublishError` via `except Exception`; logs; returns None. RFC-002 fire-and-forget preserved byte-for-byte.
- `Agent._publish_or_raise` — **unchanged** code; `MqttPublishError` naturally propagates (no explicit re-raise).
- `Agent.publish_sync` — **unchanged** code; `_publish_or_raise` raises BEFORE `event.wait(timeout)` → RFC-002 fast-fail restored for rc failures. Finally cleanup (RFC-006/007) still runs.
- Auto-reply (RFC-003) — errors contained; RC failure at `self.publish(reply_topic, ...)` swallowed by fire-and-forget; dispatcher worker thread continues.
- Dispatcher (RFC-004) — worker-loop two-layer exception isolation preserved; MqttPublishError from a handler task increments `error_count`; next task runs.

### Runtime verification (as of 2026-08-02)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
- RFC-012 dedicated file `tests/unit/test_mqtt_broker_publish_result.py` — **74 passed** in ~0.15 s (9 categories: A basic lifecycle × 10, B rc validation × 13, C state gate × 11, D QoS unchanged × 4, E Agent integration × 10, F auto-reply/dispatcher × 3, G exception contract × 13, H payload × 4, I concurrency × 6).
- `tests/unit/test_mqtt_broker_lifecycle.py` — **11 passed** (3 tests refactored to prime broker to RUNNING; RFC-005 semantics preserved).
- `tests/unit/test_mqtt_broker_shutdown.py` — **53 passed** unchanged.
- `tests/unit/test_mqtt_broker_startup_bounded.py` — **74 passed** unchanged.
- `tests/unit/test_mqtt_broker_reconnect.py` — **48 passed** unchanged.
- `tests/unit/core/test_agent_publish_errors.py` — **46 passed** unchanged (uses FakeBroker).
- `tests/unit/core/test_agent_publish_sync.py` — **27 passed** unchanged.
- Full combined regression: **525 passed, 0 failed, 0 xfailed(strict-pass), 2 xfailed** in ~49 s.
- Zero regression across RFC-001–011.

### Observable behavioural changes

Five narrow, all in the correctness / fast-fail direction:

1. `MqttBroker.publish` on rc failure now raises `MqttPublishError` (was: silently returned failing MessageInfo). Bug fix — no in-tree caller depended on the silent-swallow behaviour.
2. `MqttBroker.publish` from NEW / STARTING / STOPPED / any non-RUNNING state now raises `MqttPublishError(BROKER_NOT_RUNNING/STOPPING)` (was: reached paho with predictable NO_CONN). Bug fix — no in-tree caller published from those states.
3. `MqttBroker.publish` with `None` / unknown paho return raises `MqttPublishError(UNSUPPORTED_RESULT)` (was: returned the None/unknown to the caller). Bug fix.
4. `Agent._publish_or_raise` now raises on paho rc failure (was: silently returned None). RFC-002 fast-fail contract RESTORED for rc failures.
5. `Agent.publish_sync` on rc failure now fast-fails in < 50 ms (was: waited full response timeout). RFC-002 contract restored; verified elapsed < 0.5 s vs 5 s timeout in `test_E43`.

### Known residuals NOT resolved by RFC-012

- **Publish-vs-stop full linearization barrier** — RFC-012 §B modification 2 explicitly acknowledges the residual race: after the gate's pre-call snapshot but before `client.publish` runs, a concurrent stop() may set `_stopping=True`. paho's immediate rc validation catches this as `PAHO_REJECTED`, but there is no guarantee that publish "definitely did not reach paho" post-stop. **Open / Documented** — future "publish/stop operation barrier" RFC.
- **QoS 1/2 delivery acknowledgment** — `wait_for_publish` bounded pattern not implemented; deferred to a future "MQTT delivery confirmation" RFC.
- **`qos` / `retain` public kwargs** — not implemented; paired with QoS RFC.
- **`MessageBroker` ABC result contract** — kept as `publish(self, topic, payload)` per RFC-010 §7.16 / RFC-011 §7.16 discipline; third-party subclasses unaffected.
- **Publish metrics / counters** — deferred (parity with RFC-008/009/010/011).
- **Offline publish queue / retry / backoff / batching / rate limiting** — separate RFCs.
- **Other broker implementations** (Redis / ROS / DDS) — R-22 unregistered.
- **R-10.5 non-daemon interpreter-exit blocking** — unchanged at RFC-012 time; subsequently addressed as far as is architecturally possible by RFC-013 (2026-08-03) — see "Resolution (R-10.5)" below.

---

### Resolution (R-10.5)

- **Status**: **PARTIALLY RESOLVED / OPERATIONALLY MITIGATED** — 2026-08-03, see [RFC-013 ThreadWorker process-exit policy](../rfc/RFC-013-thread-worker-process-exit-policy.md) (Implemented). **Deliberately not marked fully Resolved**: the in-process residual is architectural and permanent.

**What RFC-013 changed** — observability, diagnostics, and operator guidance. It changed **no** runtime control flow: `daemon=False` (RFC-009 §7.13) is preserved verbatim, `STOP_TIMEOUT` remains retriable, `WorkerState` is unchanged, `ThreadWorker.stop` keeps its signature and `bool` return, and ProcessWorker / broker / dispatcher / `Parcel` / wire are untouched.

**Four additive read-only properties on `ThreadWorker`** (`src/agentflow/core/agent_worker.py`):

| Property | Type | Contract |
|---|---|---|
| `thread_alive` | `bool` | `work_thread is not None and work_thread.is_alive()` |
| `thread_daemon` | `Optional[bool]` | `work_thread.daemon`; `None` when no thread |
| `worker_thread_ident` | `Optional[int]` | `work_thread.ident` (OS tid, for `py-spy` / `gdb`); `None` when no thread, and `None` before `start()` per CPython `Thread.ident` semantics |
| `requires_process_restart` | `bool` | conjunction of the three conditions below |

All four are **computed on every read — no cache, no logging, no state mutation**, and take no lock (each snapshots `self.work_thread` into a local, then calls `Thread.is_alive()` lock-external, preserving RFC-009 §F lock hygiene). Safe to poll from any thread, including a health-probe thread.

**`requires_process_restart` precise semantics** — `True` iff **all three hold at the instant of the read**:

1. `state == WorkerState.STOP_TIMEOUT`
2. `thread_alive is True`
3. `thread_daemon is False`

- **`True` means**: right now a live non-daemon worker thread has missed its stop deadline, so the interpreter will not exit while it runs — **guaranteeing process exit requires external containment or a process restart**.
- **`True` does NOT mean** the thread is permanently unrecoverable. The blocking call may still return and a retried `stop()` may still succeed. It is a present-tense condition, not a prognosis.

**Recovery — the property is self-clearing** (no reset call, not a latch):

- Blocker releases naturally and the thread exits, *without* a retry → `thread_alive` goes `False` → property `False`, **even though `state` may still read `STOP_TIMEOUT`** (state is history; the property is now). Verified by `test_J75` / `test_K88`.
- Blocker releases and `stop()` is retried → `state` → `STOPPED` → property `False`. Verified by `test_J76` / `test_K89`.

**`Agent.terminate` diagnostics** (`src/agentflow/core/agent.py`) — on the `worker.stop() is False` path, reads are **capability-based** (`getattr(worker, name, default)`), so ProcessWorker / `FakeWorker`, which do not expose the properties, yield `False` and take the pre-existing path:

- `requires_process_restart is True` → **ERROR**, containing worker type, state, thread ident, alive, daemon, the phrase *"external process restart or supervisor containment required"*, and an RFC-013 reference. **At most one such ERROR per `terminate()` invocation**; no cross-invocation cache/dedup and no background re-alerting.
- `requires_process_restart is False` → the pre-existing **WARNING** path, unchanged.

Signature and return type unchanged; **never-raise preserved** — the diagnostic reads are themselves contained so a worker property that raises cannot break the contract (`test_L96`), and the branch holds no `raise` statement (`test_L98`, AST-pinned). The library calls **no `os._exit`** anywhere in `src/agentflow/` (`test_L97` / `test_M101`) and uses no ctypes async cancellation (`test_M102`).

**Runtime evidence** — subprocess characterisation (real exit codes / timeout observation), 44 cases retained and extended to a **73-test** suite:

- Wedged **non-daemon** ThreadWorker thread **prevents interpreter exit**; the parent must kill the process (`test_A2`, `test_C14`, `test_C15_C19`, `test_C20`, `test_J74`).
- **`sys.exit()` does not bypass** the non-daemon join at shutdown (`test_A4`).
- A **daemon** thread lets the process exit but may have its `finally` **truncated** — marker write missed (`test_A3`, `test_G46`, `test_G47`); this is why the daemon flip stays rejected.
- **`os._exit` skips `atexit`** and cleanup (`test_A5`, `test_A7`).
- **ProcessWorker offers bounded terminate/kill escalation** with an observable exit code (`test_F41`, `test_F43`, `test_F44`); ThreadWorker structurally cannot (`test_F45`).
- **Final hard containment is the external supervisor's job** — parent reclaims via `terminate()` then `kill()` (`test_H54`, `test_H55`).

**Dimension-by-dimension status**:

| Dimension | Status |
|---|---|
| **Detection** | **Resolved** — condition is observable and machine-checkable in-process |
| **In-process forced thread termination** | **Not supported by design** — RFC-013 §5 Options B (`daemon=True`), F (`os._exit`), J (ctypes async cancellation) all rejected; no safe CPython mechanism exists |
| **Operational containment** | **Supported** — ProcessWorker for high-risk handlers, or an external supervisor for hard containment |
| **Overall** | **Partially Resolved / Operationally Mitigated** |

**Operator guidance shipped**: [`docs/deployment/worker-type-selection.md`](../deployment/worker-type-selection.md), [`docs/deployment/systemd.md`](../deployment/systemd.md), [`docs/deployment/container-liveness.md`](../deployment/container-liveness.md). These describe a health endpoint only as an **integration contract and illustrative sketch** — AgentFlow ships no health endpoint, no HTTP server, and no metrics exporter.

**Known residuals NOT resolved by RFC-013**:

- **The in-process residual itself is permanent.** Once a non-daemon Python thread is wedged in an uninterruptible call, nothing inside the process can reclaim it. This is a CPython property, not an AgentFlow defect.
- **`WorkerState.UNRECOVERABLE`** — deferred with rationale (RFC-013 §5 Option D / Appendix A).
- **`daemon=True` opt-in kwarg** — deferred to a future high-risk-handler containment RFC (Appendix B).
- **Auto-fallback ThreadWorker → ProcessWorker** — deferred (§5 Option G).
- **Metrics API / health endpoint implementation** — deferred; contract only.
- **`BaseException` worker-side observability** — unchanged, still deferred (see R-10.2 residuals).

---

## R-11 — Dynamic `setattr` in `_on_connect` can overwrite methods with `None`

- **Status**: **RESOLVED** (2026-12-30, issue #67, PR #114). `_on_connect` no longer touches the hooks:
  - `Agent._configure_event_handlers` installs them during activation, after `on_activating()` and before the broker is created, so it does not depend on the broker type.
  - Each hook is looked up by enum member, qualified name, then name. `None` counts as absent, and only configured hooks are set.
  - A value that is not callable makes activation fail with a `TypeError`.
  - **Verification:** `tests/unit/core/test_agent_event_handler_config.py`.
- **Severity**: Medium
- **Category**: Correctness
- **File / Function / Line** (historical): `src/agentflow/core/agent.py:515–517` in `_on_connect`
- **Evidence** (historical):
  ```python
  for event in EventHandler:
      attr_name = str(event).lower()[len('EventHandler.'):]
      setattr(self, attr_name, self.get_config(str(event), getattr(self, attr_name, None)))
  ```
- **Trigger** (historical): User passes an `EventHandler.*` key with a `None` value in config.
- **Impact** (historical): The corresponding method (e.g. `on_activate`, `on_message`) becomes `None`; subsequent invocation raises `TypeError: 'NoneType' object is not callable`.
- **Confidence**: Medium
- **Recommended verification test** (was): `Agent(config={EventHandler.ON_ACTIVATE: None}).start()` and observe.

---

## R-12 — Dead signature branch in `_activate`

- **Severity**: Low
- **Category**: Correctness
- **File / Function / Line**: `src/agentflow/core/agent.py:219–225` in `_activate`
- **Evidence**:
  ```python
  elif isinstance(sig.parameters.get('self'), Agent):
      self.on_activate(self)
  ```
  `sig.parameters['self']` is a `Parameter`, never an `Agent`. This branch is unreachable.
- **Trigger**: N/A (dead code).
- **Impact**: A user who defines `def on_activate(self, agent)` expecting `agent` receives `self.config` instead (falls through to else branch).
- **Confidence**: High
- **Recommended verification test**: Static verification by reading code.

---

## R-13 — publish result is discarded at every layer

- **Status**: **RESOLVED** (2026-07-26) — see [RFC-002](../rfc/RFC-002-publish-error-propagation.md)
- **Severity**: Medium
- **Category**: Message Reliability / Observability
- **File / Function / Line** (historical): `src/agentflow/broker/mqtt_broker.py:106–107` `MqttBroker.publish` returns paho `MessageInfo`; `src/agentflow/core/agent.py:305–314` `Agent.publish` returns `None` unconditionally.
- **Trigger** (historical): Broker overload; disconnected client; QoS mismatch.
- **Impact** (historical): Caller could not distinguish success from failure; publish failures were silently swallowed by `Agent.publish` and, when reached from `publish_sync`, surfaced only as a plain `TimeoutError` after the full timeout elapsed, with no reference to the underlying cause.
- **Confidence at discovery**: High
- **Recommended verification test** (was): Mock paho `client.publish` to return `MessageInfo(rc=1, mid=…)`; verify caller has no way to observe this.

### Resolution

- **Resolved on**: 2026-07-26
- **RFC**: [RFC-002 — publish error propagation](../rfc/RFC-002-publish-error-propagation.md) (Implemented)
- **Scope of change** (RFC-002 §6):
  - `src/agentflow/core/agent.py` — added `Agent._publish_or_raise(topic, data=None) -> None` as an **internal** (single-underscore) strict variant. Wraps `data` as a Parcel, forwards to the broker, propagates every broker exception unchanged, and raises `RuntimeError("Cannot publish: no broker attached")` when `self._broker is None`.
  - `src/agentflow/core/agent.py` — `Agent.publish` refactored to call `_publish_or_raise` inside its existing `try/except Exception: logger.exception(...)`. Public signature and fire-and-forget contract preserved: still returns `None` on every outcome, still swallows every `Exception`.
  - `src/agentflow/core/agent.py` — `Agent.publish_sync` now calls `self._publish_or_raise(topic, pcl)` in place of `self.publish(topic, pcl)`. The `try/finally` structure from RFC-001 is unchanged.
- **Behavioural changes** (public signatures unchanged):
  - `publish_sync` propagates the broker's **original exception object** (same type, same message, same traceback) instead of masking it as `TimeoutError`. Verified for `RuntimeError`, `ConnectionError`, `TimeoutError`, `OSError`.
  - `publish_sync` fast-fails on publish error (measured elapsed < 50 ms against a mocked broker that raises synchronously) instead of waiting the full `timeout`.
  - `publish_sync` with `_broker is None` raises `RuntimeError("Cannot publish: no broker attached")` immediately, not `TimeoutError` after the full timeout.
  - The true-timeout case (broker accepted the publish but no response arrived within the deadline) continues to raise `TimeoutError` with the existing message shape.
  - `Agent.publish` behaviour is byte-identical to the pre-RFC state — fire-and-forget callers see no difference.
- **Interaction with R-02 cleanup**: intact. RFC-001's `try/finally` in `publish_sync` runs on every exit path (success, true timeout, broker-publish exception, missing broker). Verified by `test_publish_sync_cleans_up_handler_when_broker_publish_raises`, `test_publish_sync_calls_broker_unsubscribe_when_broker_publish_raises`, `test_publish_sync_cleans_up_handler_when_broker_is_none`, `test_publish_sync_with_none_broker_does_not_crash_on_cleanup`.
- **Runtime verification** (as of 2026-07-26):
  - Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
  - Result: **114 passed, 0 failed, 0 xfailed, 0 xpassed** in 1.82 s.
  - Behaviours directly asserted:
    - **Original exception type preserved** (4 types) — `test_publish_sync_propagates_broker_exception_unchanged[exc*]`, `test_publish_or_raise_reraises_broker_exception[exc*]`.
    - **Original exception object preserved** (identity check) — `test_publish_sync_raises_original_broker_exception_object`.
    - **Original message preserved** — `test_publish_sync_preserves_broker_exception_message`.
    - **Fast fail** (< 50 ms with `timeout=1.0`) — `test_publish_sync_fast_fails_when_broker_publish_raises`, `test_publish_sync_fails_fast_when_broker_is_none`.
    - **Missing broker** — `test_publish_sync_raises_RuntimeError_when_broker_is_none`, `test_publish_or_raise_raises_RuntimeError_when_broker_is_none`.
    - **True timeout still surfaces as `TimeoutError`** — `test_publish_sync_TimeoutError_still_used_for_true_timeout`.
    - **Fire-and-forget contract preserved** — `test_publish_swallows_broker_exception_and_returns_none[exc*]`, `test_publish_never_reraises_broker_exception[exc*]`, `test_publish_returns_none_when_broker_is_none`, `test_publish_return_value_cannot_distinguish_success_from_failure`.
    - **Caller has an escape hatch** — `test_publish_or_raise_lets_caller_distinguish_success_from_failure`.
  - Test files touching this fix: `tests/unit/core/test_agent_publish_errors.py` (46 tests), `tests/unit/core/test_agent_publish_sync.py` (3 R-02 crossover tests updated to reflect the new exception type on the publish-failure path).
- **Known issues NOT resolved by this fix** (tracked separately):
  - **R-01** — `BinaryParcel` still `pickle.loads` on wire bytes.
  - **R-03** — MQTT reconnect + re-subscribe still not implemented.
  - **R-04** — `Agent._on_message` still spawns one short-lived thread per received message.
  - **R-05** — suspected reply loop still unverified.
  - **Concurrent same-`topic_wait` race** — `Agent.subscribe` silently overwrites when two callers pick the same explicit `topic_wait`. RFC-001's identity guard prevents cleanup from making this worse, but the underlying race is unchanged.
  - **Broker-side `MessageInfo`** — `MqttBroker.publish` and `_publish_or_raise` still discard the paho `MessageInfo` (rc/mid). RFC-002 explicitly deferred this to a future RFC on broker observability.

---

## R-14 — Shared dictionaries without locks

- **Status**: **RESOLVED** (2026-10-13). `__topic_handlers` was fully synchronised via [RFC-007](../rfc/RFC-007-handler-registry-ownership.md) on 2026-07-27. `_children` / `_parents` followed:
  - **Issues #6 / #13:** writes happen under `_holon_lock`.
  - **Issue #57, copy-on-write:** a new member replaces the dict instead of growing it. Code iterating one, such as a user hook while other members register, never sees it change size, and readers need no lock. A known member's re-registration (#6) updates its entry in place: the keys do not change, and no copy is made, so a round of re-registrations stays linear.
  - **Issue #57, hooks:** a raising `on_register_child` no longer skips the `register_parent` answer, and a raising `on_register_parent` no longer escapes the handler. Both are logged.
  - **Verification:** `tests/unit/core/test_holon_registry_concurrency.py`.
- **Severity**: Medium
- **Category**: Concurrency
- **File / Function / Line** (historical): `__topic_handlers`, `_children`, `_parents` in `agent.py`
- **Trigger** (historical): Concurrent subscribe and message delivery, or concurrent parent/child registrations.
- **Impact** (historical): Compound TOCTOU (`if topic in d: warn; d[topic] = h`) could lose a warning or overwrite unexpectedly; rare visibility issues on `__topic_handlers` reads by `_on_message`.
- **Confidence at discovery**: Medium.
- **Recommended verification test** (was): Stress test with N threads registering distinct then colliding topics; observe warning counts vs actual final state.

### Runtime confirmation of `__topic_handlers` residual risks (before RFC-007)

The `__topic_handlers` slice of R-14 was upgraded to runtime-confirmed via `tests/unit/core/test_agent_publish_sync_cross_api.py` (12 characterisation tests documenting three residual risks after RFC-006 landed):

- **R.6-1** — direct `Agent.subscribe('T', new_handler)` while a `publish_sync` waiter was active on `'T'` silently overwrote the waiter's handler. Waiter timed out; response was routed to the replacement.
- **R.6-2** — direct `Agent.unsubscribe('T')` while a `publish_sync` waiter was active popped the waiter's handler and called `broker.unsubscribe('T')`. Waiter timed out; late response fell through to `Agent.on_message` (RFC-003 R-fallback-silent).
- **R.6-3** — `Agent._on_message` read `__topic_handlers` with two independent operations (`in` check, then `.get()`) — a TOCTOU window between them could produce inconsistent dispatch decisions under concurrent mutation.

### Resolution (for `__topic_handlers` only)

- **Resolved on**: 2026-07-27
- **RFC**: [RFC-007 — handler registry ownership](../rfc/RFC-007-handler-registry-ownership.md) (Implemented)

**Final implementation** (RFC-007 A + C + D combined):

- New internal types in `src/agentflow/core/agent.py` (leading-underscore, not re-exported):
  - `_HandlerOwnerType(Enum)`: `NORMAL`, `PUBLISH_SYNC`.
  - `_HandlerRecord(frozen dataclass)`: `(owner_type, handler)`.
- `Agent.__topic_handlers` value type changed from `Callable` to `_HandlerRecord`.
- **All registry mutations and reads** now happen inside `with self._handlers_lock:` (the RLock introduced in RFC-006):
  - `Agent.subscribe`: check owner; if PUBLISH_SYNC → raise; else warn (rebind case) + register as NORMAL. `broker.subscribe` outside the lock.
  - `Agent.unsubscribe`: check owner; if PUBLISH_SYNC → raise; else pop. `broker.unsubscribe` outside the lock.
  - `Agent.publish_sync` register: check any existing record; if NORMAL → raise (`would trample it`); else register as PUBLISH_SYNC. `broker.subscribe` outside the lock. *Since RFC-014 §8 (2026-10-12): the PUBLISH_SYNC handler is a `_ReplyRouter` shared by concurrent calls, so an existing PUBLISH_SYNC record is joined rather than raising `already awaited`.*
  - `Agent.publish_sync` finally: **triple check** — record exists AND `owner_type is PUBLISH_SYNC` AND `handler is handle_response` → pop. `broker.unsubscribe` outside the lock. *Since RFC-014 §8: `handler is` the call's router, and only the last call to leave pops it; join + subscribe and leave + unsubscribe run under `_reply_topics_lock`.*
  - `Agent._on_message`: single-snapshot read under the lock decides `is_specific_handler` and `topic_handler` together. Dispatcher enqueue and handler invocation happen outside the lock.

### Collision contract (`TopicWaitCollisionError`; the first scenario was lifted by RFC-014 §8)

| Scenario | Message keyword |
|---|---|
| ~~publish_sync vs publish_sync (RFC-006)~~ | no longer raised since RFC-014 §8 (2026-10-12): the calls share the topic |
| publish_sync vs NORMAL (RFC-007) | `"already registered by a normal subscribe handler; publish_sync would trample it"` |
| direct subscribe vs PUBLISH_SYNC (RFC-007) | `"reserved by an active publish_sync waiter; direct subscribe is refused"` |
| direct unsubscribe vs PUBLISH_SYNC (RFC-007) | `"reserved by an active publish_sync waiter; direct unsubscribe is refused"` |

### Compatibility

- **`Agent.subscribe` NORMAL rebind**: preserved — warn + overwrite as before (RFC-006 §7.11 / RFC-007 §7.5).
- **`Agent.unsubscribe` on NORMAL topic**: preserved — pop + broker.unsubscribe as before.
- **Public signatures** of `Agent.publish` / `publish_sync` / `subscribe` / `unsubscribe` / `_on_message`: unchanged.
- **Parcel, Message Schema, Broker API**: unchanged.
- **`_HandlerRecord` / `_HandlerOwnerType`**: internal names (leading underscore); not re-exported.

### Lock hygiene (RFC-007 §7.10)

`_handlers_lock` is never held across:

- `broker.subscribe` / `broker.unsubscribe` / `broker.publish`
- `dispatcher.enqueue`
- handler invocation
- `_publish_or_raise` / `event.wait`

Verified by four dedicated tests: `test_handlers_lock_is_reentrant_from_broker_subscribe_callback`, `test_handlers_lock_is_reentrant_from_broker_unsubscribe_callback`, `test_handler_can_safely_call_subscribe_from_within_dispatch`, `test_dispatcher_enqueue_happens_outside_handlers_lock`.

### Runtime verification (as of 2026-07-27)

- Command: `PYTHONPATH=src /home/eric/anaconda3/envs/actbot/bin/python -m pytest tests/unit`
- Result: **256 passed, 0 failed, 0 xfailed(strict-pass), 2 xfailed** in 12.03 s.
- RFC-007 dedicated file `tests/unit/core/test_agent_publish_sync_cross_api.py` — **19 passed** (4 categories: cross-API protection × 4, compatibility × 3, registry shape × 3, `_on_message` semantics + stress × 5, lock hygiene × 4).
- 3 independent stability re-runs — all 19/19 pass, no flakes observed.
- R-01 / R-02 (27) / R-03 (48) / R-04 (33) / R-05 (21) / R-13 (46) / RFC-006 same-API (21) — combined 196 tests pass **unchanged**.
- 2 xfails preserved (correlation ID / multi-handler fan-out — deferred to future RFC).

### Still open under R-14

The `__topic_handlers` slice is resolved. The following R-14 residuals **remain Open** (out of RFC-007 scope):

- `_children` — parent's child registry; still an unlocked dict.
- `_parents` — child's parent registry; still an unlocked dict.

Fixing these would require a similar lock + accessor policy for `Agent._notify_children` / `_notify_parents` / `_handle_children` / `_handle_parents`. Deferred to a future RFC.

### Future work (deferred from RFC-007)

- **Correlation ID** — a Parcel metadata field to distinguish concurrent same-topic requests; would allow multiple publish_sync callers to coexist on the same `topic_wait` and receive their own responses. Requires Parcel schema change (R-20 territory).
- **Multi-handler fan-out per topic** — `__topic_handlers` value becomes a list; delivery notifies every handler; needed for pub-sub with multiple observers.
- **Waiter queue** — publish_sync waiters chain rather than collide; needs correlation ID to route responses.
- *Correlation ID and shared waiters: implemented 2026-10-12 in [RFC-014](../rfc/RFC-014-request-reply-correlation.md) (#36).*
- **Parcel metadata** — broader schema evolution (R-20).
- **ProcessWorker** — cross-process registry synchronisation; requires shared-memory / IPC design.

---

## R-15 — `ConfigName` symbol referenced but does not exist

- **Severity**: Medium
- **Category**: Configuration / Documentation
- **File / Function / Line**:
  - Consumers: `exe_test/1pmc.py:8`, `exe_test/1psc.py:8`, `exe_test/1csp.py:8`, `exe_test/mp1c.py:8`, `exe_test/mpmc.py:8`, `exe_test/mpmc-sp.py:8`, `exe_test/test1.py:14`
  - Definition location that would satisfy: `src/agentflow/core/config.py` — only `CONCURRENCY_TYPE` (module-level string) exists (line 24). No `ConfigName` class.
- **Trigger**: Running any `exe_test/*.py`.
- **Impact**: `ImportError: cannot import name 'ConfigName' from 'agentflow.core.config'`.
- **Confidence**: High
- **Recommended verification test**: `python -c "from agentflow.core.config import ConfigName"`.

---

## R-16 — Unused `tkinter` import in Agent

- **Status**: **RESOLVED** (2026-10-11, #47) — the import, which was on `agent.py:12` (not `:8`), was removed. `tests/unit/test_headless_import.py` imports the public entry points in a fresh interpreter that blocks tkinter.
- **Severity**: Medium
- **Category**: Correctness / Portability
- **File / Function / Line**: `src/agentflow/core/agent.py:8` `from tkinter import N`
- **Trigger**: Any environment without Tk (minimal Docker images, servers without X libraries).
- **Impact**: `ImportError: No module named 'tkinter'` → the whole framework fails to import.
- **Confidence**: Medium — depends on the deployment environment.
- **Recommended verification test**: `python -c "from agentflow.core.agent import Agent"` in a minimal Python container.

---

## R-17 — `dict[str, function]` annotation uses undefined `function` type

- **Severity**: Low
- **Category**: Correctness
- **File / Function / Line**: `src/agentflow/core/agent.py:45`
- **Evidence**: `function` is not a Python built-in type nor imported. Python does not evaluate PEP 604 annotations at runtime unless `typing.get_type_hints` is called.
- **Trigger**: Any tool that evaluates class-level type hints (e.g. `dataclasses.dataclass`, `pydantic`, static type checkers, `typing.get_type_hints(Agent)`).
- **Impact**: `NameError: name 'function' is not defined`.
- **Confidence**: High
- **Recommended verification test**: `typing.get_type_hints(Agent)`.

---

## R-18 — No unregister / heartbeat / liveness detection between parents and children

- **Status**: **PARTIALLY RESOLVED** (2026-10-11, issue #6). Membership now converges regardless of start order, reconnects and parent restarts; see [Membership convergence](#membership-convergence-2026-10-11-issue-6). Expiry (unregister / LWT / heartbeat) remains **Open**, because a dead child still stays in `_children`.
- **Severity**: High
- **Category**: Fault Isolation
- **File / Function / Line**: `src/agentflow/core/agent.py:367–386` (`__register_child`, `__register_parent`); no counterpart delete methods anywhere in the file (grep-confirmed).
- **Trigger**: A child process crashes, is killed, or loses broker connection.
- **Impact**: Parent's `_children` dict never shrinks; subsequent `_notify_child` publishes to a dead topic silently (nothing to detect it). No task reassignment path exists.
- **Confidence**: High
- **Recommended verification test**: Start child + parent; kill child; verify `_children` still contains the dead child id, and that `_notify_child` succeeds silently.

### Membership convergence (2026-10-11, issue #6)

**Problem.** `register_child` was sent once, on the first connection only, and a parent never asked for registrations. A parent therefore knew its children only if it was online first. A parent restart (new `agent_id`) or a reconnect lost the membership, and `_notify_children('terminate')` returned early on an empty `_children`, so terminate never reached such a subtree.

**Change** (`src/agentflow/core/agent.py`):

- On every (re)connect, an agent re-sends `register_child` if it has a parent, and broadcasts the new internal control subject `parent_online` on `to_child.{name}`.
- A child that receives `parent_online` on its parent channel `to_child.{parent_name}` from another agent answers that parent only, on `{parent_id}.to_parent.{parent_name}`. It ignores the copies on `to_child.{name}`: its own echo, or a same-name replica's broadcast. `parent_online` never reaches `on_parents_message`.
- `__register_child` / `__register_parent` are idempotent under `_holon_lock`, which is runtime-only. A repeated registration refreshes the entry, and `on_register_child` / `on_register_parent` fire once per member.
- While the first `on_register_child` for a child is still running, duplicates get no `register_parent` answer; the first registration answers once its hook returns.

**Compatibility.** The wire format is unchanged apart from the new `parent_online` subject.

- Pre-change agents pass `parent_online` to `on_parents_message` as an unknown subject.
- A pre-change parent is not idempotent, so it calls `on_register_child` again each time a post-change child reconnects. Upgrade parents (including mid-tier agents) before their children.
- `on_children_message` / `on_parents_message` still see every `register_child` / `register_parent`, including repeats. Use `on_register_child` / `on_register_parent` for membership events.

**Verification.** `tests/unit/core/test_holon_membership.py` (15 tests on `tests/fakes/fake_bus.py`) and `tests/wire/test_holon_wire.py` (real MqttBroker clients; child first → server drops every connection → parent replaced → terminate cascades).

**Still open.** Membership expiry (LWT / `unregister_child`, roadmap P1-4) and QoS 1 for control messages (#4).

### Mid-tier terminate echo storm (2026-10-11, issue #5)

**Problem.** A mid-tier agent (e.g. `b.a`) listens on `to_child.b.a`, the channel for messages addressed to agents named `b.a`, and broadcasts to its own children on that same topic. The broker echoes a client's own publishes back (MQTT 3.1.1 has no no-local). So one `terminate` from the root made `b.a` receive its own `terminate`, run `_terminate` again, broadcast again, and start one more delayed-stop thread each round, until the 1 s stop fired. On a capped FakeBus, the mid-tier and leaf bodies each ran 147 times. Membership convergence (#6) made this reachable in every start order.

**Change** (`src/agentflow/core/agent.py`):

- `_terminate` runs its body once: a test-and-set under the runtime-only `_terminate_lock`. Later calls, whether from a worker stop, a parent's `terminate` or an echo, return immediately. So one broadcast and one delayed-stop thread per agent. If the body does not finish (e.g. `Thread.start` fails, or a `KeyboardInterrupt` lands), the flag is cleared again, so the next request retries instead of leaving the agent unstoppable.
- `_handle_parents` drops any message whose `parent_id` is the agent itself (its own broadcast echoed back). It neither acts on it nor passes it to `on_parents_message`.

**Verification.** `tests/unit/core/test_holon_terminate.py` (3-level hierarchy on a FakeBus capped at 300 deliveries):

- Each body runs once.
- The mid-tier broadcasts once, with no dropped deliveries.
- The cascade reaches every level.
- `_terminate` is idempotent, and one that failed part-way can be retried.
- The agent's own broadcast never reaches its own `on_parents_message`.

`tests/wire/test_holon_terminate_wire.py` checks the same 3-level cascade over real MqttBroker clients, where the mid-tier publishes `terminate` exactly once.

**Compatibility.** Message shapes are unchanged. `on_parents_message` no longer receives the agent's own broadcasts.

**Still open.** Control-message authentication (#13) is tracked under R-26. The same-name replica `terminate` that this left open was fixed under #38; see R-09.

---

## R-19 — Parcel version field is never validated

- **Severity**: Medium
- **Category**: Message Contract
- **File / Function / Line**: `src/agentflow/core/parcel.py:6` (`VERSION = 3`), `parcel.py:103–107` (`_set_managed_data` accepts any version).
- **Trigger**: Older/newer agent version emits a parcel with a different `version`.
- **Impact**: Schema drift is silent; no error, no upgrade path.
- **Confidence**: High
- **Recommended verification test**: Feed a parcel with `version=1` — expect no error.
- **Status**: **RESOLVED** (2026-10-12, issue #15).
  - Decoding requires the envelope's `version` to be an int from 1 to `VERSION`, in both encodings. A missing, future, malformed or boolean version raises `ParcelDecodeError` (a `TypeError`). So does a payload without an AgentFlow prefix.
  - Unknown envelope keys are ignored on purpose: additive optional fields (RFC-014 `correlation_id`, RFC-015 `message_id`) must not break older receivers.
  - `Agent._on_message` counts undecodable messages (`decode_failure_count`) and logs them at a rate-limited WARNING without a traceback. Before, each one escaped into `MqttBroker._on_message` and was logged with a full traceback.
  - Hostile envelopes stay on that path:
    - the rejected version is never printed in full, because an int too large to print would make the message itself raise;
    - deeply nested JSON is a decode failure;
    - anything else a decoder raises is counted the same way;
    - the logged reason and topic are escaped and length-capped, so a sender cannot forge or flood log lines.
  - Still open, for the envelope redesign (roadmap P2-1):
    - a version in the prefix, checked before the body is parsed or unpickled;
    - a raw codec for consuming non-AgentFlow MQTT traffic;
    - a size limit before decoding (#34).
  - Verification: `tests/unit/core/test_parcel_decoding.py`.

---

## R-20 — No message-level metadata for tracing (messageId, correlationId, timestamp, source, attempt)

- **Severity**: Medium
- **Category**: Observability
- **File / Function / Line**: `src/agentflow/core/parcel.py:95–107` (envelope contents are `version`, `content`, `topic_return`, `error` only).
- **Trigger**: Any production incident triage.
- **Impact**: Cannot correlate publish → subscribe → response; cannot deduplicate; cannot detect stale messages.
- **Confidence**: High
- **Recommended verification test**: Read the parcel schema.
- **Status**: **PARTIALLY RESOLVED** (2026-10-12, issue #36, [RFC-014](../rfc/RFC-014-request-reply-correlation.md)).
  - The envelope now carries an optional `correlation_id`. `publish_sync` stamps a fresh one on every request, auto-replies echo it, and `publish_sync` ignores replies to other requests, such as a late reply to an earlier call on the same `topic_wait`.
  - Uncorrelated parcels encode exactly as before.
  - Message ids and deduplication followed on 2026-10-12 (#4, [RFC-015](../rfc/RFC-015-delivery-guarantees.md); see R-27).
  - Still open: timestamp, source, trace context (#65), deadline, attempt, and the per-agent reply inbox (P2-2).

---

## R-21 — `core/wrapper.py` references undefined `VERSION` symbol

- **Status**: **RESOLVED** (2026-10-10) — `src/agentflow/core/wrapper.py` removed with issue #1 (it was unused, and `BinaryWrapper.unwrap` was a second unrestricted `pickle.loads`); see [R-01 Resolution](#resolution-2026-10-10-issue-1).
- **Severity**: Low
- **Category**: Correctness / Dead code
- **File / Function / Line**: `src/agentflow/core/wrapper.py:32` inside `TextWrapper.wrap`
- **Evidence**: `VERSION` is not imported or defined in this module.
- **Trigger**: Any call to `TextWrapper.wrap(...)`.
- **Impact**: `NameError`. Suspected dead code — no import of `wrapper` found in the source tree.
- **Confidence**: High
- **Recommended verification test**: `TextWrapper.wrap("x")`.

---

## R-22 — Stub / broken broker implementations reachable via `BrokerType`

- **Status**: **RESOLVED** (2026-10-13) — GitHub issue #42. `RedisBroker` and `RosBroker` now derive from `PlaceholderBroker`, whose `start` / `publish` / `subscribe` raise `BrokerNotAvailableError` (a `NotImplementedError`); `Agent.__activating` logs "Broker not available" as an error, does not retry and skips `on_activate`, and the worker thread or child process ends. The caller is not told: in process mode the child exits with code 0 and `ProcessWorker.state` stays RUNNING until `terminate()`, as for any failed activation (issue #8). `dds_broker.py` and `ros_noetic_broker.py` moved to `contrib/brokers/` (outside the wheel), and CI imports every module of the installed wheel. Covered by `tests/unit/test_placeholder_brokers.py`. A real DDS / ROS backend waits for the transport interface of issue #69.
- **Severity**: Low
- **Category**: Correctness / Documentation
- **File / Function / Line**:
  - `src/agentflow/broker/redis_broker.py` (stub, only logs)
  - `src/agentflow/broker/ros_broker.py` (stub, only logs)
  - `src/agentflow/broker/dds_broker.py` (references undefined `_client`, `Client` not imported; not registered in factory)
  - `src/agentflow/broker/ros_noetic_broker.py:4` (`from .. import LOGGER_NAME` fails)
  - `src/agentflow/broker/broker_maker.py:20–27` — factory only has real cases for Redis, MQTT, ROS, Empty; DDS branch missing.
- **Trigger**: User selects `BrokerType.Redis` or `BrokerType.ROS` expecting real broker behaviour.
- **Impact**: Messages appear to publish but nothing crosses the wire.
- **Confidence**: High
- **Recommended verification test**: Configure `broker_type: 'redis'`; publish a message; verify no delivery.

---

## R-23 — Naming / documentation drift

- **Severity**: Low
- **Category**: Documentation
- **File / Function / Line**:
  - `README.md` mentions `logistics/`, `unittest/` *(since issue #42 (2026-10-13) the README says `logistic/` and `tests/`)*
  - Reality: `src/agentflow/logistic/`, `unit_test/`
- **Trigger**: New contributor follows README paths.
- **Impact**: Confusion; commands like `python -m unittest discover -s unittest` fail.
- **Confidence**: High
- **Recommended verification test**: `ls src/agentflow/`.

---

## R-24 — Unexplained `time.sleep(1)` before `_connected_event.set()` and `on_connected()`

- **Severity**: Low
- **Category**: Correctness / Observability
- **File / Function / Line**: `src/agentflow/core/agent.py:529–533` in `_on_connect`
- **Evidence**: `def handle_connected(): time.sleep(1); self.__connected_event.set(); self.on_connected()`
- **Trigger**: Every successful broker connect.
- **Impact**: 1-second delay on startup; masks underlying subscribe race with no explanatory comment.
- **Confidence**: Medium — the intent is presumed to be waiting for paho subscribe ACKs.
- **Recommended verification test**: Remove sleep in a scratch branch, run parent-child tests, observe races.

---

## R-25 — `_activate` broker init default has inconsistent shape with subsequent access

- **Severity**: Medium
- **Category**: Correctness
- **File / Function / Line**: `src/agentflow/core/agent.py:180–186` in `__activating`
- **Evidence**:
  ```python
  broker_config_all = self.get_config("broker", {'broker_type': BrokerType.Empty})
  ...
  broker_name   = broker_config_all['broker_name']
  broker_config = broker_config_all[broker_name]
  ```
  The default `{'broker_type': BrokerType.Empty}` has no `'broker_name'` key; the very next line raises `KeyError` when `config["broker"]` is missing.
- **Trigger**: Agent constructed without a `broker` config entry.
- **Impact**: Agent activation fails with `KeyError` before broker retry loop begins.
- **Confidence**: High
- **Recommended verification test**: Construct `Agent(name='x', agent_config={})` and call `start()`; observe.

---

## R-26 — Holon control messages are unauthenticated

- **Status**: **PARTIALLY RESOLVED** (2026-10-12, issue #13). The forged terminate, the registration flood and the auto-reply confused deputy are closed or opt-in closable; see [Control-plane authentication](#control-plane-authentication-2026-10-12-issue-13). Reply forgery (`publish_sync` takes the first reply) and transport security remain **Open**.
- **Severity**: Medium on a trusted single-tenant broker; High on a shared one
- **Category**: Security
- **File / Function / Line**: `src/agentflow/core/agent.py` — `_handle_parents` (terminate), `_handle_children` / `__register_child` (registration), `_on_message` (auto-reply to `topic_return`), `__generate_return_topic` (reply topics).
- **Trigger**: Any client able to publish to the broker. Control topics derive from agent names (R-09).
- **Impact**:
  - A `terminate` with no `parent_id`, or from an agent that never registered the child, stopped it.
  - Forged `register_child` messages grew `_children` without bound, and each one was answered.
  - A request whose `topic_return` named a control topic made the service publish the requester's content there under its own identity. In the analysis, this terminated another subtree.
  - Reply topics came from the seedable `random` module.
- **Confidence**: High (reproduced with mocks and FakeBroker; see the issue).

### Control-plane authentication (2026-10-12, issue #13)

**Change** (`src/agentflow/core/agent.py`, new `src/agentflow/core/holon_auth.py`). A new optional `holon` config section is validated at construction like `codec`: unknown keys and wrong types raise.

- **Registered parents only.**
  - `terminate` is honoured only when its `parent_id` is a registered parent; one without a `parent_id` is ignored.
  - `register_parent` counts only on the child's own channel `{agent_id}.to_child.{parent_name}`, where parents send it. Before, one published on a broadcast topic made anyone a parent without knowing any agent id.
  - The dispatcher does not order messages, so a parent's `terminate` can overtake its `register_parent`. Such a terminate is deferred and runs when that parent registers. At most 8 wait, for 10 s each, oldest dropped first.
  - A terminating parent first waits, at most 3 s, for `on_register_child` hooks still running, so those children get `register_parent` before its broker stops.
  - With `holon.control_secret`, an authenticated terminate needs no registration.
  - `holon.trust_unregistered_parents: True` restores the old behaviour.
  - Without a secret, this check stops only senders that cannot observe the holon's traffic, because parent ids appear in every parent broadcast.
- **`holon.max_children`** (default unlimited). A new child beyond the cap is refused under `_holon_lock`: no `register_parent` answer, and no `on_register_child` / `on_children_message`. Known children may still re-register.
  - The default stays unlimited because members never expire yet (R-18). Leave headroom for children that restart.
- **`holon.control_secret`** (str or bytes, at least 16 bytes), opt-in.
  - The control subjects `terminate`, `register_child`, `register_parent` and `parent_online` carry `auth = {v, ts, mac}`. The MAC is HMAC-SHA256 over a canonical JSON of the topic, the millisecond timestamp and the message as the receiver sees it after a JSON round trip.
  - Control data that cannot be signed (NaN, bytes, ...) is logged and not sent.
  - Receivers drop control messages that are unsigned, tampered, sent to another topic, malformed, or further than `holon.control_max_age` (default 300 s) from the local clock. Verification never raises.
  - Application subjects stay unauthenticated, like every other topic.
  - The `auth` field is stripped before hooks run, and agents without a secret ignore it.
- **Auto-replies.** An auto-reply is withheld when `topic_return` is a holon control topic (`to_child.*`, `to_parent.*`, or their `{agent_id}.`-prefixed forms). The handler still runs.
- **Reply topics** come from `secrets`.
- **Logging.**
  - Refused messages are logged at WARNING on the 1st, 2nd, 4th, ... occurrence per kind and at DEBUG otherwise, so a flood cannot flood the log.
  - The three log lines that print the Agent config mask `holon.control_secret`.

**Compatibility.**

- Message shapes are unchanged without a secret.
- A `terminate` from an unregistered sender is now ignored. Tools that stop agents by publishing on `to_child.{name}` need `trust_unregistered_parents`, or must be a registered parent.
- `control_secret` must be set on every agent of a holon at once. An agent without it sends unsigned control messages, which secret-holding agents drop.
- The config log lines still print broker credentials (#14). The redaction proposed in #81 masks every key containing `secret` and would replace the `holon.control_secret` masking.

**Verification.**

- `tests/security/test_holon_control_auth.py` (62 tests) covers:
  - registered-parent terminate, including the deferred, expiring and bounded cases;
  - `register_parent` arriving on a broadcast topic;
  - a parent terminating during a slow registration hook;
  - `max_children` and config validation;
  - HMAC binding, both Parcel encodings, and malformed or unsignable input;
  - the secret never being logged;
  - a FakeBus holon sharing a secret, and agents with another secret;
  - auto-reply topics and reply-topic randomness.
- `tests/wire/test_holon_terminate_wire.py`: a 3-level holon sharing a secret converges and terminates over real MqttBroker clients, and every control message on the wire is signed.

**Still open.**

- `publish_sync` takes the first reply on its topic; correlation ids (#36) and per-agent inboxes (roadmap P2-2) remain.
- Replays on the same topic within the age window are not detected. The operations are idempotent (#5, #6).
- The opt-in secret is shared by the whole holon, and any holder can impersonate any member.
- TLS, per-agent broker accounts and ACLs (#3) remain the primary defence; the holon v2 namespace (P2-7) would let ACLs restrict who writes control topics.
- `_parents` is not capped; without a secret, a sender who knows a child's id can still add entries on its channel.

---

## R-27 — At-most-once delivery (QoS 0) with silent losses and no message id

- **Status**: **PARTIALLY RESOLVED** (2026-10-12, issues #4, #17 and #35, [RFC-015](../rfc/RFC-015-delivery-guarantees.md)). Persistent sessions are opt-in (#17) and the outbound buffer is bounded (#35, see R-29). With the default clean session the broker still keeps nothing for a disconnected subscriber.
- **Severity**: High
- **Category**: Message reliability
- **File / Function / Line**:
  - `src/agentflow/broker/mqtt_broker.py`: `publish`, `subscribe`, `_recover_subscriptions` (QoS 0 only; clean session).
  - `src/agentflow/core/agent.py`: `publish` (returned `None` and swallowed errors); `_on_message` (ignored the result of `enqueue()`).
  - `src/agentflow/core/parcel.py`: no message id in the envelope.
- **Trigger**: a connection drop while a message is in flight; a full dispatcher; a broker error on publish.
- **Impact**:
  - Holon control messages and RPC requests / replies vanished without trace.
  - Requesters waited for their full timeout.
  - Nothing could deduplicate, so at-least-once delivery was impossible (CLAUDE.md invariant 3).
- **Confidence**: High (reproduced with FakeBroker; see the issue).

### Delivery guarantees (2026-10-12, issue #4)

**Change**: see RFC-015.
- `MessageBroker.publish` / `subscribe` take keyword-only `qos` / `retain`. MqttBroker hands them to paho and resubscribes with each topic's QoS.
- Holon control messages, `publish_sync` requests and auto-replies travel at QoS 1, on topics subscribed at QoS 1. Application traffic defaults to QoS 0 and takes a `qos` keyword.
- Every message carries a fresh `message_id`, and an agent handles each id once (4096-id window).
- `Agent.publish` returns `True` / `False`.
- A request the dispatcher drops is answered at once with an "overloaded" error reply carrying its correlation id.

**Compatibility**:
- Every message gains an envelope key (`message_id`) that older receivers ignore.
- `Agent.publish` returns a bool instead of `None`.
- The broker methods gain keyword-only parameters with the old defaults.

**Verification**: `tests/unit/test_mqtt_broker_qos.py`, `tests/unit/core/test_delivery_guarantees.py`.

**Still open**:
- Persistent sessions and stable client ids: available since #17 (RFC-015 §6), opt-in. With the default clean session the broker still keeps nothing for a disconnected subscriber.
- Bounding the outbound buffer: resolved by #35 (see R-29).
- Decode-failure observability: resolved by #15 (see R-19).
- Duplicates beyond the window, or from senders without ids, still reach handlers, which should stay idempotent.

---

## R-28 — Payloads decoded on the network thread, without size or byte limits

- **Status**: **RESOLVED** (2026-10-12, issue #34). The outbound direction is resolved by #35 (see R-29).
- **Severity**: Medium
- **Category**: Resource management
- **File / Function / Line**:
  - `src/agentflow/core/agent.py` `_on_message`, which decoded before enqueuing;
  - `src/agentflow/core/dispatcher.py`, whose queue was bounded by count only;
  - `src/agentflow/core/parcel.py`, where TextParcel made a sliced copy before decoding.
- **Trigger**: a large or slow-to-decode payload; a stream of large messages while the dispatcher is saturated.
- **Impact**:
  - The paho network thread was blocked while decoding, delaying every subscription and PINGREQ.
  - Messages the full queue was about to drop were decoded anyway.
  - Up to 1024 large messages could sit in memory, against CLAUDE.md invariant 5.
- **Confidence**: High (reproduced; see the issue).

### Payload limits and off-thread decoding (2026-10-12, issue #34)

**Change.**
- `_on_message` (network thread) only does cheap, topic-based work:
  - the size gate: a payload over `codec.max_payload_bytes`, default 16 MiB, is dropped undecoded and counted in `decode_failure_count`;
  - the early-message gate (#17);
  - the handler lookup;
  - enqueuing the raw bytes.
- `__handle` on a dispatcher thread decodes, deduplicates (#4) and handles the message.
- `dispatch.max_queued_bytes` (default 256 MiB) bounds the payload bytes waiting for a dispatcher thread, and the bytes held by the early-message gate.
- A message the queue cannot take is dropped without decoding. A request (RFC-003) of at most 64 KiB is decoded on the receiving thread only to answer it "overloaded" (#4). Its message id is recorded then, so neither a copy still waiting in the queue nor a later redelivery runs a request whose requester was told it was dropped. This holds within the 4096-id deduplication window. If the reply cannot be sent, the id is released, so that a redelivery runs.
- Held messages are released within the byte budget as well as the queue capacity.
- TextParcel decodes from a `memoryview`, without a sliced copy.

**Compatibility.**
- Payloads over 16 MiB are now dropped. Raise `codec.max_payload_bytes` if a deployment sends larger messages.
- Decode failures and deduplication now happen on dispatcher threads, so their counters update asynchronously.

**Verification**: `tests/unit/core/test_payload_limits.py`:
- oversized payloads not decoded, and the default limit;
- decoding off the receiving thread;
- no decode for queue-full drops;
- byte budget, for queued and held messages;
- config validation.

**Outbound direction**: resolved by #35 (see R-29).

---

## R-29 — Unbounded outbound queue on a slow or stalled link

- **Status**: **RESOLVED** (2026-10-12, issue #35).
- **Severity**: Medium
- **Category**: Resource management
- **File / Function / Line**:
  - `src/agentflow/broker/mqtt_broker.py` `publish`, which set no limit and exposed no pending count;
  - paho's outgoing packet queue, to which `max_queued_messages` does not apply at QoS 0.
- **Trigger**: publishing faster than the link drains: a slow network, a stalled broker, a full TCP window.
- **Impact**:
  - Every publish "succeeded" while paho's queue, and the process's memory, grew without bound (CLAUDE.md invariant 5).
  - Nothing reported the backlog.
- **Confidence**: High (reproduced over a stalled loopback link: 100 MiB accepted).

### Outbound limit (2026-10-12, issue #35)

**Change.**
- MqttBroker tracks each publish from the paho call until paho reports it sent: QoS 0 once written to the socket, QoS ≥ 1 once acknowledged. It is kept per mid in publish order, because paho reuses mids after 65535.
- Each pending publish counts its payload, its topic and a fixed 2 KiB for paho's bookkeeping. That overhead was measured with tracemalloc at about 2 KB per queued 100-byte message, so counting payloads alone understated memory 10–20× for small messages.
- A publish that would take the pending bytes past the `max_pending_bytes` broker option (default 64 MiB) raises `MqttBackpressureError` before paho is called. It is a `MqttPublishError` with reason `backpressure`, and a transport-neutral `PublishBackpressureError`.
- `Agent.publish` returns `False`, counts it in `publish_backpressure_count` and logs it without a traceback (WARNING on the 1st, 2nd, 4th, ... refusal). `publish_sync` raises it.
- A connection loss forgets unsent QoS 0 messages, as paho drops them. QoS ≥ 1 ones stay pending until paho resends them and they are acknowledged.
- `recovery_metrics()` reports `pending_publish_count` and `pending_publish_bytes`.

**Compatibility.**
- A publisher that outruns its link by more than 64 MiB now gets `False` (or an exception from `publish_sync`) instead of growing memory. Raise `max_pending_bytes` for bursty, high-volume senders.
- A single payload larger than `max_pending_bytes` can never be sent.
- At the default limit, at most about 32 000 small messages can be pending.

**Verification**:
- `tests/unit/test_mqtt_broker_backpressure.py` covers:
  - tracking by mid, including reused mids;
  - the cost per message, the limit and its default;
  - a report that arrives before `publish()` returns;
  - disconnects;
  - a paho call that raises;
  - option validation;
  - `Agent.publish`.
- `tests/wire/test_outbound_backpressure_wire.py`: stalls the loopback server and expects backpressure, then a backlog that stays while the link is stalled and drains once it moves again.
- A review probe published 150 000 messages over a stalled link. The tracked count matched paho's queue exactly, far beyond 65 535, and returned to 0 after the drain.

**Not covered**: the per-message overhead is an estimate for CPython 3.11–3.13 and paho 2.1. Only MqttBroker enforces the limit.

---

## Summary table (sorted by severity, then confidence)

| ID | Severity | Confidence | Status | Title |
|---|---|---|---|---|
| R-01 | Critical | High | **Resolved 2026-10-10 (issue #1)** | `pickle.loads` on wire bytes |
| R-02 | High | High | **Resolved 2026-07-26 (RFC-001)** | `publish_sync` handler / subscription leak |
| R-03 | High | High | **Resolved 2026-10-10 (RFC-005 + issue #2)** | No MQTT reconnect / no re-subscribe |
| R-04 | High | High | **Resolved 2026-07-26 (RFC-004)** | Unbounded per-message thread creation |
| R-08 | High | High | Open | Parent-process `publish` silently fails in process mode |
| R-09 | High | High | **Partially resolved 2026-10-11 (#38)**: same-name replica / grandchild addressing fixed; name validation and namespace still open | Topic derived from unsanitised `Agent.name`; naming collisions |
| R-10 | High | High | **Resolved 2026-08-03 (RFC-008 + RFC-009 + RFC-010 + RFC-011 + RFC-012 + RFC-013)** — worker layer bounded (RFC-008/009); broker stop bounded (RFC-010); broker start bounded (RFC-011); broker publish result validated + gated (RFC-012); `Agent.terminate` / `Agent.__activating` / `publish_sync` all bounded with RFC-002 fast-fail restored; R-10.5 made observable + operationally mitigated (RFC-013). Residuals: R-10.5 non-daemon interpreter-exit (**Partially Resolved / Operationally Mitigated** — in-process residual is permanent by design; hard containment is a supervisor responsibility) + publish-vs-stop full linearisation barrier (**Open / Documented**). | `Worker.stop()` / `MqttBroker.start()` / `MqttBroker.stop()` / `MqttBroker.publish()` observability + boundedness |
| R-18 | High | High | **Partially resolved 2026-10-11 (#6)**: membership converges; expiry still open | No child/parent unregister / heartbeat |
| R-27 | High | High | **Partially resolved 2026-10-12 (#4, RFC-015)**: QoS 1 for control / RPC, message ids with deduplication, `publish` returns bool, dropped requests answered; persistent sessions opt-in (#17), outbound buffer bounded (#35); the default clean session still loses messages for a disconnected subscriber | At-most-once delivery, silent losses |
| R-05 | High | Medium | **Resolved 2026-07-26 (RFC-003)** | Suspected reply loop |
| R-06 | High | High | **Partially Resolved 2026-07-28 (RFC-008)** — R-06.1 pickle / R-06.2 unbounded join / R-06.4 parent-child contract done; R-06.3 heartbeat + child-exception IPC still Open | Process-mode pickling + ProcessWorker lifecycle |
| R-07 | High | Medium | Open | BaseException handlers |
| R-11 | Medium | Medium | **Resolved 2026-12-30 (#67)**: hooks installed before the broker is created; `None` counts as absent | `_on_connect` `setattr(...None...)` overwrites methods |
| R-13 | Medium | High | **Resolved 2026-07-26 (RFC-002)** | publish result discarded |
| R-14 | Medium | Medium | **Resolved 2026-10-13** — `__topic_handlers` (RFC-007); `_children` / `_parents` locked writes (#6 / #13), copy-on-write and contained hooks (#57) | Shared dicts without locks |
| R-15 | Medium | High | Open | `ConfigName` referenced but missing |
| R-16 | Medium | Medium | **Resolved 2026-10-11 (#47)** | `from tkinter import N` |
| R-19 | Medium | High | **Resolved 2026-10-12 (#15)**: version validated, undecodable messages counted with rate-limited logging | Parcel `version` never validated |
| R-20 | Medium | High | **Partially resolved 2026-10-12 (#36 RFC-014, #4 RFC-015)**: request/reply `correlation_id` and `message_id`; timestamp, source, trace context still open | No message metadata for tracing |
| R-25 | Medium | High | Open | Broker config default shape mismatch |
| R-28 | Medium | High | **Resolved 2026-10-12 (#34)**: payload size limit before decoding, decoding on dispatcher threads, byte-bounded queue; outbound bounded by #35 (R-29) | Payloads decoded on the network thread without limits |
| R-29 | Medium | High | **Resolved 2026-10-12 (#35)**: `max_pending_bytes` outbound limit (default 64 MiB); backpressure reported as `publish` → `False` | Unbounded outbound queue on a slow or stalled link |
| R-26 | Medium | High | **Partially resolved 2026-10-12 (#13)**: registered-parent terminate, `max_children`, opt-in HMAC, auto-reply guard; reply forgery and TLS / ACL still open | Holon control messages unauthenticated |
| R-12 | Low | High | Open | Dead signature branch in `_activate` |
| R-17 | Low | High | Open | `dict[str, function]` |
| R-21 | Low | High | **Resolved 2026-10-10 (issue #1)** | `wrapper.py` `VERSION` undefined |
| R-22 | Low | High | **Resolved 2026-10-13 (issue #42)** | Stub / broken broker implementations |
| R-23 | Low | High | Open | README / directory drift |
| R-24 | Low | Medium | Open | Unexplained sleep in `_on_connect` |
