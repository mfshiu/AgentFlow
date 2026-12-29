"""Configured EventHandler hooks through Agent startup (issue #67)."""

import threading

import pytest

from agentflow.core.agent import Agent
from agentflow.core.config import EventHandler
from tests.fakes.fake_broker import FakeBroker


def _broker_config(broker_type):
    return {"broker_name": "test", "test": {"broker_type": broker_type}}


class ConnectingBroker(FakeBroker):
    def start(self, options):
        super().start(options)
        self._notifier._on_connect()


@pytest.mark.parametrize(
    "key",
    [
        EventHandler.ON_ACTIVATE,
        "EventHandler.ON_ACTIVATE",
        "ON_ACTIVATE",
    ],
)
def test_connected_agent_calls_configured_activation_hook(monkeypatch, key):
    monkeypatch.setattr(
        "agentflow.core.agent.BrokerMaker.create_broker",
        lambda maker, broker_type, notifier: ConnectingBroker(notifier),
    )
    called = threading.Event()
    agent = Agent("connected-hook", {"broker": _broker_config("mqtt"), key: called.set})
    try:
        agent.start_thread()
        assert called.wait(2)
    finally:
        agent.terminate()


def test_empty_broker_calls_enum_hook_instead_of_lower_priority_aliases():
    called = threading.Event()
    qualified = threading.Event()
    short = threading.Event()
    agent = Agent("empty-hook", {
        "broker": _broker_config("empty"),
        EventHandler.ON_ACTIVATE: called.set,
        "EventHandler.ON_ACTIVATE": qualified.set,
        "ON_ACTIVATE": short.set,
    })
    try:
        agent.start_thread()
        assert called.wait(2)
        assert not qualified.is_set()
        assert not short.is_set()
    finally:
        agent.terminate()


def test_none_preserves_subclass_hook_on_first_connection(monkeypatch):
    monkeypatch.setattr(
        "agentflow.core.agent.BrokerMaker.create_broker",
        lambda maker, broker_type, notifier: ConnectingBroker(notifier),
    )
    called = threading.Event()

    class RecordingAgent(Agent):
        def on_activate(self):
            called.set()

    agent = RecordingAgent("default-hook", {
        "broker": _broker_config("mqtt"),
        "EventHandler.ON_ACTIVATE": None,
    })
    try:
        agent.start_thread()
        assert called.wait(2)
    finally:
        agent.terminate()


@pytest.mark.parametrize("broker_type", ["mqtt", "empty"])
def test_on_activating_can_configure_a_worker_local_hook(monkeypatch, broker_type):
    if broker_type == "mqtt":
        monkeypatch.setattr(
            "agentflow.core.agent.BrokerMaker.create_broker",
            lambda maker, broker_type, notifier: ConnectingBroker(notifier),
        )
    activated = threading.Event()

    class RecordingAgent(Agent):
        def on_activating(self):
            self.set_config("EventHandler.ON_ACTIVATE", activated.set)

    agent = RecordingAgent("local-hook", {"broker": _broker_config(broker_type)})
    try:
        agent.start_thread()
        assert activated.wait(2)
    finally:
        agent.terminate()


def test_non_callable_hook_fails_startup_before_broker_creation(monkeypatch):
    created = threading.Event()

    def fake_broker(maker, broker_type, notifier):
        created.set()
        return FakeBroker(notifier)

    monkeypatch.setattr("agentflow.core.agent.BrokerMaker.create_broker", fake_broker)
    agent = Agent("bad-hook", {"broker": _broker_config("empty"), EventHandler.ON_MESSAGE: 42})
    try:
        agent.start_thread()
        agent.work_process.join(timeout=2)
        assert isinstance(agent._agent_worker.last_exception, TypeError)
        assert "ON_MESSAGE" in str(agent._agent_worker.last_exception)
        assert not created.is_set()
        assert callable(agent.on_message)
    finally:
        agent.terminate()
