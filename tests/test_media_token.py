"""
MediaToken 单元测试

覆盖：
- 签发 / 校验 happy path（载荷是身份：task_id / step_id / kind / track / ts_ms）
- 错误 secret / 错误签名 / kind 不匹配 / 过期 / 格式错误
- 载荷形状：段必带非负 ts_ms；init 不得携带 ts_ms；缺 track / 未知 kind 一律拒
- 默认单例：环境变量未设置时使用 ephemeral secret，测试间正确隔离
"""

import base64
import hashlib
import hmac
import json
import time

import pytest

from app.routers.utils.media_token import (
    MediaToken,
    MediaTokenError,
)


_SECRET = b"test-secret-key-12345"
_FUTURE = 4_102_444_800  # 2100-01-01，避免用例随时间老化


def _token_with_payload(secret: bytes, payload: dict) -> str:
    """绕过 `sign` 的形状校验，用给定 payload 直接签名 —— 用于喂畸形载荷。"""

    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    payload_bytes = json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    sig = hmac.new(secret, payload_bytes, hashlib.sha256).digest()
    return f"{_b64(payload_bytes)}.{_b64(sig)}"


class TestMediaTokenSignVerify:
    def setup_method(self):
        self.mt = MediaToken(secret=_SECRET, default_ttl=300)

    def test_sign_and_verify_segment(self):
        token = self.mt.sign(
            task_id=42,
            step_id=1,
            kind="segment",
            track="processed",
            ts_ms=1_700_000_000_000,
        )
        payload = self.mt.verify(token, kind="segment")
        assert (payload.task_id, payload.step_id) == (42, 1)
        assert payload.kind == "segment"
        assert payload.track == "processed"
        assert payload.ts_ms == 1_700_000_000_000
        assert payload.run_id is None
        assert payload.expiry > int(time.time())

    def test_sign_and_verify_init(self):
        token = self.mt.sign(task_id=42, step_id=7, kind="init", track="raw")
        payload = self.mt.verify(token, kind="init")
        assert payload.kind == "init"
        assert (payload.task_id, payload.step_id) == (42, 7)
        assert payload.track == "raw"
        assert payload.ts_ms is None
        # 防止 init token 被当 segment token 用
        with pytest.raises(MediaTokenError, match="Kind mismatch"):
            self.mt.verify(token, kind="segment")

    def test_payload_carries_identity_not_filename(self):
        """载荷里没有 `f`：名字是域的命名渲染，不进协议。"""
        token = self.mt.sign(1, 1, "segment", track="raw", ts_ms=1_000)
        payload_b64 = token.split(".", 1)[0]
        pad = (-len(payload_b64)) % 4
        raw = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * pad))
        assert "f" not in raw
        assert raw["track"] == "raw"
        assert raw["ts_ms"] == 1_000

    def test_kind_none_skips_check(self):
        token = self.mt.sign(1, 1, "segment", track="raw", ts_ms=1)
        assert self.mt.verify(token).kind == "segment"

    def test_wrong_secret_rejected(self):
        token = self.mt.sign(1, 1, "segment", track="raw", ts_ms=1)
        attacker = MediaToken(secret=b"wrong-secret", default_ttl=300)
        with pytest.raises(MediaTokenError, match="Signature mismatch"):
            attacker.verify(token)

    def test_tampered_payload_rejected(self):
        token = self.mt.sign(1, 1, "segment", track="raw", ts_ms=1)
        # 替换 payload 部分（保留原签名）
        _, sig = token.split(".", 1)
        forged_payload = self.mt.sign(
            999, 1, "segment", track="raw", ts_ms=1
        ).split(".", 1)[0]
        with pytest.raises(MediaTokenError, match="Signature mismatch"):
            self.mt.verify(f"{forged_payload}.{sig}")

    def test_token_valid_at_boundary(self):
        token = self.mt.sign(1, 1, "segment", track="raw", ts_ms=1, ttl=10, now=1000)
        # 1009 < expiry(1010) 可用；1010 == expiry 已过期
        assert self.mt.verify(token, now=1009).expiry == 1010
        with pytest.raises(MediaTokenError, match="expired"):
            self.mt.verify(token, now=1010)

    def test_malformed_token_rejected(self):
        for bad in ["", "no-dot", "...", "x" * 10, "!!!.!!!"]:
            with pytest.raises(MediaTokenError):
                self.mt.verify(bad)

    def test_segment_requires_ts_ms(self):
        with pytest.raises(ValueError, match="non-negative ts_ms"):
            self.mt.sign(1, 1, "segment", track="raw")

    def test_segment_rejects_negative_ts_ms(self):
        with pytest.raises(ValueError, match="non-negative ts_ms"):
            self.mt.sign(1, 1, "segment", track="raw", ts_ms=-1)

    def test_init_rejects_ts_ms(self):
        with pytest.raises(ValueError, match="must not carry ts_ms"):
            self.mt.sign(1, 1, "init", track="raw", ts_ms=1_000)

    def test_empty_track_rejected(self):
        with pytest.raises(ValueError, match="track must be a non-empty string"):
            self.mt.sign(1, 1, "init", track="")

    def test_invalid_kind_rejected(self):
        with pytest.raises(ValueError, match="Invalid kind"):
            self.mt.sign(1, 1, "badkind", track="raw")  # type: ignore[arg-type]

    def test_empty_secret_rejected(self):
        with pytest.raises(ValueError, match="must not be empty"):
            MediaToken(secret=b"", default_ttl=60)

    def test_zero_ttl_rejected(self):
        with pytest.raises(ValueError, match="default_ttl"):
            MediaToken(secret=b"x", default_ttl=0)
        mt = MediaToken(secret=b"x", default_ttl=60)
        with pytest.raises(ValueError, match="ttl"):
            mt.sign(1, 1, "segment", track="raw", ts_ms=1, ttl=0)


class TestPayloadShape:
    """签名有效、载荷形状非法 —— verify 必须拒（路由层把它映射成 403）。"""

    def setup_method(self):
        self.mt = MediaToken(secret=_SECRET, default_ttl=300)

    def _sign(self, **overrides):
        payload = {"t": 1, "s": 2, "k": "init", "track": "raw", "e": _FUTURE}
        payload.update(overrides)
        return _token_with_payload(_SECRET, payload)

    def test_missing_track(self):
        payload = {"t": 1, "s": 2, "k": "init", "e": _FUTURE}
        with pytest.raises(MediaTokenError, match="Missing field: track"):
            self.mt.verify(_token_with_payload(_SECRET, payload))

    def test_legacy_filename_payload_rejected(self):
        """旧版载荷（带 `f`、无 `track`）：换版后在途 token 一律拒，靠重取 playlist 恢复。"""
        payload = {"t": 1, "s": 2, "k": "init", "f": "raw_init.mp4", "e": _FUTURE}
        with pytest.raises(MediaTokenError, match="Missing field: track"):
            self.mt.verify(_token_with_payload(_SECRET, payload))

    def test_unknown_kind(self):
        with pytest.raises(MediaTokenError, match="Unknown kind"):
            self.mt.verify(self._sign(k="bogus"))

    def test_segment_without_ts_ms(self):
        with pytest.raises(MediaTokenError, match="non-negative ts_ms"):
            self.mt.verify(self._sign(k="segment"))

    def test_segment_with_negative_ts_ms(self):
        with pytest.raises(MediaTokenError, match="non-negative ts_ms"):
            self.mt.verify(self._sign(k="segment", ts_ms=-5))

    def test_init_with_ts_ms(self):
        with pytest.raises(MediaTokenError, match="must not carry ts_ms"):
            self.mt.verify(self._sign(k="init", ts_ms=1_000))

    def test_run_id_is_optional(self):
        assert self.mt.verify(self._sign(r=7)).run_id == 7
        assert self.mt.verify(self._sign()).run_id is None


class TestMediaTokenDefault:
    def setup_method(self):
        MediaToken.reset_default()

    def teardown_method(self):
        MediaToken.reset_default()

    def test_default_singleton(self, monkeypatch):
        # 注入固定 secret
        monkeypatch.setattr(
            "app.settings.settings.media_token_secret", "fixed-secret-from-settings"
        )
        a = MediaToken.default()
        b = MediaToken.default()
        assert a is b
        token = a.sign(1, 1, "segment", track="raw", ts_ms=1)
        assert b.verify(token).task_id == 1

    def test_default_falls_back_to_ephemeral_secret(self, monkeypatch):
        monkeypatch.setattr("app.settings.settings.media_token_secret", "")
        mt = MediaToken.default()
        # 随机生成；至少能签发与校验
        token = mt.sign(1, 2, "init", track="raw")
        payload = mt.verify(token)
        assert payload.task_id == 1
        assert payload.step_id == 2
