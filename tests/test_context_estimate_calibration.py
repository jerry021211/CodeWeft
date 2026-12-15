"""Prompt-token estimate calibration.

``inspect_request`` deliberately overestimates prompt tokens (two UTF-8 bytes per
token), which makes compaction fire far below the real model window.
``ContextManager.update_estimate_calibration`` learns the observed bias from real
provider usage and feeds it back as a multiplier on the raw estimate.

These tests pin both halves: the scaling itself, and the bounds that stop a few
anomalous samples from silently disabling compaction.
"""

from __future__ import annotations

from dataclasses import asdict
import unittest

from codeagent.context.budget import (
    RequestBudgetError,
    enforce_request,
    inspect_request,
)
from codeagent.context.manager import (
    ESTIMATE_RATIO_MAX,
    ESTIMATE_RATIO_MIN,
    ContextManager,
)
from codeagent.context.models import ContextConfig, RuntimeState
from codeagent.events import CallbackEventSink, EventEmitter


def _request(content: str = "hello", **overrides):
    value = {
        "model": "example-model",
        "system": "System instructions.",
        "messages": [{"role": "user", "content": content}],
        "tools": [{"name": "read_file", "input_schema": {"type": "object"}}],
        "max_tokens": 1000,
    }
    value.update(overrides)
    return value


class RequestRatioTests(unittest.TestCase):
    def test_default_ratio_preserves_the_historical_estimate(self) -> None:
        budget = inspect_request(**_request())
        self.assertEqual(budget.estimation_ratio, 1.0)
        self.assertEqual(
            budget.raw_estimated_prompt_tokens, budget.estimated_prompt_tokens
        )
        self.assertEqual(
            budget.estimated_total_tokens, budget.estimated_prompt_tokens + 1000
        )

    def test_ratio_scales_only_the_token_numbers(self) -> None:
        raw = inspect_request(**_request())
        scaled = inspect_request(**_request(), ratio=0.5)
        self.assertEqual(scaled.request_chars, raw.request_chars)
        self.assertEqual(scaled.text_request_chars, raw.text_request_chars)
        self.assertEqual(
            scaled.raw_estimated_prompt_tokens, raw.raw_estimated_prompt_tokens
        )
        self.assertEqual(scaled.estimation_ratio, 0.5)
        self.assertAlmostEqual(
            scaled.estimated_prompt_tokens / raw.estimated_prompt_tokens, 0.5, delta=0.01
        )

    def test_calibration_never_changes_what_is_sent(self) -> None:
        raw = inspect_request(**_request("中文🙂"))
        scaled = inspect_request(**_request("中文🙂"), ratio=0.4)
        self.assertEqual(raw.request_chars, scaled.request_chars)
        self.assertEqual(raw.multimodal_blocks, scaled.multimodal_blocks)
        self.assertEqual(raw.media_payload_chars, scaled.media_payload_chars)
        self.assertEqual(raw.estimation_method, scaled.estimation_method)

    def test_hand_built_budget_treats_itself_as_raw(self) -> None:
        from codeagent.context.budget import RequestBudget

        budget = RequestBudget(request_chars=10, estimated_prompt_tokens=5,
                               output_reserve_tokens=1, estimated_total_tokens=6,
                               multimodal_blocks=0)
        self.assertEqual(budget.raw_estimated_prompt_tokens, 5)
        self.assertEqual(budget.estimation_ratio, 1.0)

    def test_invalid_ratios_are_rejected(self) -> None:
        for value in (0, -1, 0.0, True, "0.5", float("nan"), float("inf")):
            with self.subTest(ratio=value), self.assertRaises(ValueError):
                inspect_request(**_request(), ratio=value)

    def test_enforce_request_forwards_ratio(self) -> None:
        window = 18000
        with self.assertRaises(RequestBudgetError):
            enforce_request(**_request("x" * 35000), context_window_tokens=window)
        # The same request passes once the estimate is calibrated.
        enforce_request(**_request("x" * 35000), context_window_tokens=window, ratio=0.5)


class CalibrationTests(unittest.TestCase):
    def test_ratio_moves_towards_observed_usage(self) -> None:
        context = ContextManager()
        context.state.estimate_prompt_tokens = 1000
        for _ in range(8):
            context.update_estimate_calibration(550)
        self.assertAlmostEqual(context.state.estimate_ratio, 0.55, delta=0.02)
        self.assertEqual(context.state.estimate_samples, 8)

    def test_warmup_samples_move_faster_than_steady_state(self) -> None:
        context = ContextManager()
        context.state.estimate_prompt_tokens = 1000
        context.update_estimate_calibration(500)
        # One warmup sample moves halfway from the 1.0 starting point.
        self.assertAlmostEqual(context.state.estimate_ratio, 0.75, delta=0.01)
        context.update_estimate_calibration(500)
        self.assertAlmostEqual(context.state.estimate_ratio, 0.625, delta=0.01)

    def test_ratio_is_clamped(self) -> None:
        context = ContextManager()
        context.state.estimate_prompt_tokens = 1000
        for _ in range(50):
            context.update_estimate_calibration(300)
        self.assertGreaterEqual(context.state.estimate_ratio, ESTIMATE_RATIO_MIN)
        self.assertLessEqual(context.state.estimate_ratio, ESTIMATE_RATIO_MAX)

    def test_anomalous_samples_are_ignored(self) -> None:
        context = ContextManager()
        context.state.estimate_prompt_tokens = 1000
        for value in (0, -5, 10, 5000):
            context.update_estimate_calibration(value)
        self.assertEqual(context.state.estimate_ratio, 1.0)
        self.assertEqual(context.state.estimate_samples, 0)

    def test_missing_raw_estimate_skips_calibration(self) -> None:
        context = ContextManager()
        context.update_estimate_calibration(500)
        self.assertEqual(context.state.estimate_ratio, 1.0)
        self.assertEqual(context.state.estimate_samples, 0)

    def test_state_defaults_are_uncalibrated(self) -> None:
        state = RuntimeState()
        self.assertEqual(state.estimate_ratio, 1.0)
        self.assertEqual(state.estimate_samples, 0)
        self.assertEqual(state.estimate_prompt_tokens, 0)

    def test_checkpoint_keeps_calibration_but_not_the_pending_sample(self) -> None:
        context = ContextManager()
        request = _request()
        context.prepare_before_model_call(**request)
        context.update_estimate_calibration(inspect_request(**request).estimated_prompt_tokens // 2)
        checkpoint = asdict(context.state)
        self.assertEqual(checkpoint["estimate_samples"], 1)
        self.assertLess(checkpoint["estimate_ratio"], 1.0)
        self.assertNotIn("estimate_prompt_tokens", checkpoint)

        context.prepare_before_model_call(**_request("different content"))
        self.assertEqual(asdict(context.state), checkpoint)
        restored = ContextManager(state=RuntimeState(**checkpoint))
        self.assertEqual(restored.state.estimate_prompt_tokens, 0)
        restored.update_estimate_calibration(50)
        self.assertEqual(asdict(restored.state), checkpoint)


class PressureFollowsCalibrationTests(unittest.TestCase):
    """Compaction pressure must use the calibrated number, not raw bytes."""

    content = "x" * 32000
    max_tokens = 1000

    def _window(self) -> int:
        """Sit above the compaction ratio but still inside the hard window."""
        raw = inspect_request(
            model="example-model",
            system="System instructions.",
            messages=[{"role": "user", "content": self.content}],
            tools=[],
            max_tokens=self.max_tokens,
        )
        return raw.estimated_total_tokens + self.max_tokens

    def _projected_payload(self, ratio: float) -> dict:
        events = []
        context = ContextManager(config=ContextConfig(mode="off"))
        context.state.estimate_ratio = ratio
        context.prepare_before_model_call(
            [{"role": "user", "content": self.content}],
            event_emitter=EventEmitter(CallbackEventSink(events.append)),
            system="System instructions.",
            tools=[],
            model="example-model",
            max_tokens=self.max_tokens,
            model_window={"context_window_tokens": self._window()},
        )
        return next(
            event.payload
            for event in events
            if event.type == "context.request_projected"
        )

    def test_uncalibrated_estimate_triggers_pressure(self) -> None:
        self.assertTrue(self._projected_payload(1.0)["cleanup_boundary"])

    def test_calibrated_estimate_removes_false_pressure(self) -> None:
        self.assertFalse(self._projected_payload(0.5)["cleanup_boundary"])

    def test_telemetry_reports_both_numbers(self) -> None:
        payload = self._projected_payload(0.5)
        self.assertEqual(payload["context_window_source"], "unknown")
        self.assertEqual(payload["context_window_tokens"], self._window())
        self.assertEqual(payload["estimation_ratio"], 0.5)
        self.assertAlmostEqual(
            payload["raw_estimated_prompt_tokens"] / 2,
            payload["estimated_prompt_tokens"],
            delta=2,
        )

    def test_raw_estimate_is_recorded_for_the_next_sample(self) -> None:
        context = ContextManager(config=ContextConfig(mode="off"))
        context.prepare_before_model_call(
            [{"role": "user", "content": "hello"}],
            event_emitter=EventEmitter(CallbackEventSink(lambda _: None)),
            system="System instructions.",
            tools=[],
            model="example-model",
            max_tokens=self.max_tokens,
            model_window={"context_window_tokens": self._window()},
        )
        self.assertGreater(context.state.estimate_prompt_tokens, 0)

    def test_rejected_request_discards_the_previous_sample(self) -> None:
        context = ContextManager(config=ContextConfig(mode="off"))
        events = []
        emitter = EventEmitter(CallbackEventSink(events.append))
        context.prepare_before_model_call(**_request(), event_emitter=emitter)
        self.assertEqual(events[-1].payload["context_window_source"], "configuration")
        self.assertGreater(context.state.estimate_prompt_tokens, 0)
        with self.assertRaises(RequestBudgetError):
            context.prepare_before_model_call(
                **_request(self.content), event_emitter=emitter,
                model_window={"context_window_tokens": 2000},
            )
        self.assertEqual(events[-1].type, "context.request_blocked")
        self.assertEqual(events[-1].payload["context_window_source"], "unknown")
        self.assertEqual(context.state.estimate_prompt_tokens, 0)

    def test_zero_window_from_discovery_overrides_configuration(self) -> None:
        context = ContextManager(config=ContextConfig(context_window_tokens=2000))
        events = []
        context.prepare_before_model_call(
            **_request(self.content), event_emitter=EventEmitter(CallbackEventSink(events.append)),
            model_window={"context_window_tokens": 0, "context_window_source": "unavailable"},
        )
        self.assertEqual(events[-1].payload["context_window_source"], "unavailable")
        self.assertEqual(events[-1].payload["context_window_tokens"], 0)
        self.assertFalse(events[-1].payload["cleanup_boundary"])


if __name__ == "__main__":
    unittest.main()
