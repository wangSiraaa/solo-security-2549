from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from .errors import InvalidStateError
from .store import JsonStore, canonical_digest, new_id, utc_now

# ---------- per-segment release classification ----------

USAGE_RETEACH = "reteach"        # 可以去识别后用于再教学
USAGE_PENDING = "pending"        # 仍挂在一张未结/活动的交席上，暂不可放出
USAGE_PRESERVE = "preserve_trace"  # 只能保留原迹，不进入教学包

SEGMENT_SETTLED = "settled"
SEGMENT_PENDING = "pending"
SEGMENT_ACTIVE = "active"
SEGMENT_UNKNOWN = "unknown"

DETAIL_COARSE = "coarse"   # 概略曲线
DETAIL_PRECISE = "precise"  # 精密段
DETAIL_RANK = {DETAIL_COARSE: 0, DETAIL_PRECISE: 1}
DETAIL_BY_RANK = {rank: name for name, rank in DETAIL_RANK.items()}

# 去识别效果：概略值强去识别，精密值中等去识别；两者都已剥离身份/台/席字段。
DEID_EFFECT = {DETAIL_COARSE: "strong", DETAIL_PRECISE: "moderate"}
DEID_RANK = {"strong": 0, "moderate": 1}

PACKAGE_SCHEMA = "labbench.practice-package/v1"
PRACTICE_KIND = "practice_material"
PRACTICE_NOTICE = "练习用教学片段；不是学员结业记录，不能替代结业凭证。"

# 任何外部包、索引、提示中都不允许出现的原字段（身份与活动交席原文）。
DEFAULT_FORBIDDEN_GROUPS = (
    "student_identity",   # 姓名/学号
    "card_ids",           # 结业卡号
    "seat_ids",           # 席位号
    "bench_ids",          # 台号
    "handoff_capabilities",  # 交接码/一次性能力串
    "timestamps",         # 精确操作时间戳
)

StateResolver = Callable[[dict[str, Any]], str]
DetailPolicy = Callable[[str | None, int], list[str]]


def _coarse_reading(reading: int) -> int:
    """把原始读数粗化为十位档，作为强去识别的概略曲线点。"""
    return int(reading // 10 * 10)


def _default_detail_policy(code: str | None, reading: int) -> list[str]:
    # 默认：每段都能提供概略与精密两种已去识别产物。
    return [DETAIL_COARSE, DETAIL_PRECISE]


def classify_usage(cert: dict[str, Any], resolver: StateResolver | None) -> str:
    """结合来源结算状态给出该段的发布分类。

    显式覆盖优先；否则只有“已结清”的操作步骤才能用于再教学。
    未结/活动/未知一律按待领（fail-closed）。
    """
    override = cert.get("usage_override")
    if override in (USAGE_RETEACH, USAGE_PENDING, USAGE_PRESERVE):
        return override
    state = resolver(cert) if resolver else SEGMENT_UNKNOWN
    if state != SEGMENT_SETTLED:
        return USAGE_PENDING
    if cert.get("available_details"):
        return USAGE_RETEACH
    return USAGE_PRESERVE


def _choose_detail(available: Iterable[str], max_rank: int) -> str | None:
    choices = [d for d in available if d in DETAIL_RANK and DETAIL_RANK[d] <= max_rank]
    if not choices:
        return None
    return max(choices, key=lambda d: DETAIL_RANK[d])


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def find_forbidden(value: Any, markers: Iterable[str]) -> list[str]:
    text = _json_text(value)
    return [m for m in markers if m and m in text]


def is_completion_record(package: Any) -> bool:
    """教学包永远不能被当成结业记录：只要像结业凭证就判 True。"""
    if not isinstance(package, dict):
        return False
    if package.get("artifact_kind") != PRACTICE_KIND:
        return True
    if package.get("not_a_completion_record") is not True:
        return True
    forbidden_keys = {"card_id", "card_ids", "student_local_id", "qualification", "completion"}
    return bool(forbidden_keys & set(package))


def assert_practice_package(package: dict[str, Any]) -> None:
    """导入前守住边界：这是练习材料，不是结业记录。"""
    if is_completion_record(package):
        raise InvalidStateError("教学包不是学员结业记录，拒绝按结业凭证使用")


class ReleaseAuthority:
    """旧台在真实样件操作中逐段记下的发布用来源与用途证明。

    台账保留原始读数、来源台/席/操作号与时间戳，供本台内部复核和保留原迹；
    这些原字段永不进入外部包、索引或提示，只经去识别产物对外。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        detail_policy: DetailPolicy | None = None,
        state_resolver: StateResolver | None = None,
    ):
        self.store = JsonStore(
            Path(path),
            {"segments": {}, "packages": {}, "events": []},
        )
        self.detail_policy: DetailPolicy = detail_policy or _default_detail_policy
        self.state_resolver = state_resolver

    # ---------- provenance ----------

    def record_step(
        self,
        *,
        bench_id: str,
        seat_id: str,
        operation_id: str,
        event: dict[str, Any],
    ) -> dict[str, Any]:
        """工序完成即记录一段来源；usage 由结算状态在后段解析，不在此刻写死。"""
        step_index = int(event["step_index"])
        reading = int(event["reading"])
        available = [d for d in self.detail_policy(event.get("code"), reading) if d in DETAIL_RANK]
        readings = {DETAIL_COARSE: _coarse_reading(reading)}
        if DETAIL_PRECISE in available:
            readings[DETAIL_PRECISE] = reading
        cert = {
            "certificate_id": new_id("cert"),
            "segment_id": new_id("seg"),
            "release_alias": new_id("m"),
            "source": {
                "bench_id": bench_id,
                "seat_id": seat_id,
                "operation_id": operation_id,
            },
            "step_index": step_index,
            "code": event.get("code"),
            "title": event.get("title"),
            "reading_raw": reading,
            "readings": readings,
            "available_details": available,
            "at": event.get("at"),
            "usage_override": None,
            "created_at": utc_now(),
        }
        self.store.update(lambda data: data["segments"].__setitem__(cert["segment_id"], cert))
        return deepcopy(cert)

    def list_segments(self) -> list[dict[str, Any]]:
        return deepcopy(list(self.store.read()["segments"].values()))

    def get_segment(self, segment_id: str) -> dict[str, Any] | None:
        cert = self.store.read()["segments"].get(segment_id)
        return deepcopy(cert) if cert else None

    def set_usage(self, segment_id: str, usage: str, reason: str | None = None) -> dict[str, Any]:
        """发布台对某段的处置：例如把已可再教学的一截重新挂回待领。"""
        if usage not in (USAGE_RETEACH, USAGE_PENDING, USAGE_PRESERVE):
            raise InvalidStateError(f"未知用途分类：{usage}")

        def op(data: dict[str, Any]) -> dict[str, Any]:
            cert = data["segments"].get(segment_id)
            if not cert:
                raise InvalidStateError("片段不存在")
            cert["usage_override"] = usage
            cert["usage_override_reason"] = reason
            cert["updated_at"] = utc_now()
            data["events"].append(
                {"at": utc_now(), "action": "release_usage_set", "segment_id": segment_id,
                 "usage": usage, "reason": reason}
            )
            return deepcopy(cert)

        return self.store.update(op)

    def clear_usage(self, segment_id: str) -> dict[str, Any]:
        def op(data: dict[str, Any]) -> dict[str, Any]:
            cert = data["segments"].get(segment_id)
            if not cert:
                raise InvalidStateError("片段不存在")
            cert["usage_override"] = None
            cert.pop("usage_override_reason", None)
            cert["updated_at"] = utc_now()
            return deepcopy(cert)

        return self.store.update(op)

    # ---------- issued package ledger ----------

    def record_package(self, package: dict[str, Any]) -> None:
        def op(data: dict[str, Any]) -> None:
            pid = package["package_id"]
            rec = data["packages"].setdefault(
                pid, {"recipient_ref": package.get("recipient_ref"), "latest": 0, "revisions": {}}
            )
            rev = str(package["revision"])
            rec["revisions"][rev] = {
                "digest": package["content_digest"],
                "snapshot": deepcopy(package),
                "created_at": package["issued_at"],
            }
            rec["latest"] = max(int(rec["latest"]), int(package["revision"]))

        self.store.update(op)

    def latest_revision(self, package_id: str) -> int | None:
        rec = self.store.read()["packages"].get(package_id)
        return int(rec["latest"]) if rec else None

    def verify_issued(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """对已经寄出的缓存做来源复核：内容摘要与台账登记是否一致。"""
        if not isinstance(snapshot, dict):
            return {"ok": False, "reason": "缓存格式无效"}
        computed = canonical_digest({"segments": snapshot.get("segments"), "index": snapshot.get("index")})
        pid = snapshot.get("package_id")
        rev = str(snapshot.get("revision"))
        rec = self.store.read()["packages"].get(pid)
        if not rec:
            return {"ok": False, "reason": "台账无此包"}
        entry = rec["revisions"].get(rev)
        if not entry:
            return {"ok": False, "reason": "台账无此修订"}
        if computed != entry["digest"] or computed != snapshot.get("content_digest"):
            return {"ok": False, "reason": "内容摘要不一致"}
        if canonical_digest(
            {"segments": entry["snapshot"]["segments"], "index": entry["snapshot"]["index"]}
        ) != computed:
            return {"ok": False, "reason": "登记快照被篡改"}
        return {"ok": True, "package_id": pid, "revision": snapshot.get("revision"), "digest": computed}


class ExternalSender:
    """外校发件端：结合自身展示等级、收件校许可与逐段去识别效果生成练习包。"""

    def __init__(
        self,
        authority: ReleaseAuthority,
        *,
        sender_tier: str,
        forbidden_markers: Iterable[str] = (),
    ):
        if sender_tier not in DETAIL_RANK:
            raise InvalidStateError(f"未知展示等级：{sender_tier}")
        self.authority = authority
        self.sender_tier = sender_tier
        self.forbidden_markers = [m for m in forbidden_markers if m]

    # ---------- gating ----------

    def _effective_max_detail(self, permission: dict[str, Any], now: str) -> str:
        recipient = permission.get("max_detail", DETAIL_COARSE)
        if recipient not in DETAIL_RANK:
            recipient = DETAIL_COARSE
        until = permission.get("precise_until")
        if recipient == DETAIL_PRECISE and until:
            try:
                if datetime.fromisoformat(now) > datetime.fromisoformat(until):
                    recipient = DETAIL_COARSE
            except ValueError:
                recipient = DETAIL_COARSE
        rank = min(DETAIL_RANK[self.sender_tier], DETAIL_RANK[recipient])
        return DETAIL_BY_RANK[rank]

    def _select(
        self, permission: dict[str, Any], now: str
    ) -> tuple[list[dict[str, Any]], str]:
        max_detail = self._effective_max_detail(permission, now)
        max_rank = DETAIL_RANK[max_detail]
        allowed_usages = set(permission.get("allowed_usages", []))
        allowed_effects = set(
            permission.get("allowed_deid_effects", ["strong", "moderate"])
        )
        segments: list[dict[str, Any]] = []
        for cert in self.authority.list_segments():
            usage = classify_usage(cert, self.authority.state_resolver)
            if usage != USAGE_RETEACH:
                continue
            if USAGE_RETEACH not in allowed_usages:
                continue
            detail = _choose_detail(cert.get("available_details", []), max_rank)
            if detail is None:
                continue
            effect = DEID_EFFECT[detail]
            if effect not in allowed_effects:
                continue
            segments.append(
                {
                    "release_segment": cert["release_alias"],
                    "position": int(cert["step_index"]) + 1,
                    "code": cert.get("code"),
                    "title": cert.get("title"),
                    "detail": detail,
                    "reading": cert["readings"][detail],
                    "deid_effect": effect,
                    "usage": USAGE_RETEACH,
                    "provenance": {"source_class": "settled_practical_operation"},
                }
            )
        segments.sort(key=lambda s: (s["position"], s["release_segment"]))
        return segments, max_detail

    def _index(self, segments: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "segment_count": len(segments),
            "details": sorted({s["detail"] for s in segments}),
            "segments": [
                {
                    "release_segment": s["release_segment"],
                    "position": s["position"],
                    "detail": s["detail"],
                    "usage": s["usage"],
                }
                for s in segments
            ],
        }

    def _compose(
        self,
        *,
        package_id: str,
        revision: int,
        permission: dict[str, Any],
        segments: list[dict[str, Any]],
        max_detail: str,
        now: str,
    ) -> dict[str, Any]:
        index = self._index(segments)
        package = {
            "schema": PACKAGE_SCHEMA,
            "artifact_kind": PRACTICE_KIND,
            "not_a_completion_record": True,
            "package_id": package_id,
            "revision": revision,
            "issued_at": now,
            "recipient_ref": permission.get("recipient_ref"),
            "sender_tier": self.sender_tier,
            "effective_detail": max_detail,
            "segments": segments,
            "index": index,
            "content_digest": canonical_digest({"segments": segments, "index": index}),
            "notice": PRACTICE_NOTICE,
            "redaction": {
                "removed": list(DEFAULT_FORBIDDEN_GROUPS),
                "method": "field-level suppression + 概略值分档",
            },
        }
        self._guard(package)
        return package

    def _guard(self, payload: Any) -> None:
        hits = find_forbidden(payload, self.forbidden_markers)
        if hits:
            # 只报分类，不回显敏感原文。
            raise InvalidStateError(
                "外部包/索引/提示中混入了未获准原字段（共 %d 处，已拒绝发出）" % len(hits)
            )

    # ---------- compile / download / refetch ----------

    def build_package(self, permission: dict[str, Any], *, now: str | None = None) -> dict[str, Any]:
        now = now or utc_now()
        segments, max_detail = self._select(permission, now)
        package = self._compose(
            package_id=new_id("pkg"),
            revision=1,
            permission=permission,
            segments=segments,
            max_detail=max_detail,
            now=now,
        )
        self.authority.record_package(package)
        return package

    def refetch(
        self, package_id: str, permission: dict[str, Any], *, now: str | None = None
    ) -> dict[str, Any]:
        """重取入口：按当下片段状态与当下许可重新生成，绝不沿用已过期的旧内容。"""
        now = now or utc_now()
        latest = self.authority.latest_revision(package_id)
        if latest is None:
            raise InvalidStateError("未知练习包")
        segments, max_detail = self._select(permission, now)
        package = self._compose(
            package_id=package_id,
            revision=latest + 1,
            permission=permission,
            segments=segments,
            max_detail=max_detail,
            now=now,
        )
        self.authority.record_package(package)
        return package

    def download(
        self, package_id: str, permission: dict[str, Any], *, now: str | None = None
    ) -> dict[str, Any]:
        """下载入口：同样实时复核，只交付此刻获准的片段。"""
        now = now or utc_now()
        latest = self.authority.latest_revision(package_id)
        if latest is None:
            raise InvalidStateError("未知练习包")
        segments, max_detail = self._select(permission, now)
        index = self._index(segments)
        payload = {
            "schema": PACKAGE_SCHEMA,
            "artifact_kind": PRACTICE_KIND,
            "not_a_completion_record": True,
            "package_id": package_id,
            "revision": latest,
            "delivered_at": now,
            "sender_tier": self.sender_tier,
            "effective_detail": max_detail,
            "segments": segments,
            "index": index,
            "content_digest": canonical_digest({"segments": segments, "index": index}),
            "notice": PRACTICE_NOTICE,
        }
        self._guard(payload)
        return payload


class SafeImportInterface:
    """收件校的安全导入接口：先概略包可用，获准后亦可取精密段。"""

    def __init__(self, *, forbidden_markers: Iterable[str] = ()):
        self.forbidden_markers = [m for m in forbidden_markers if m]

    def verify_cache(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """收件侧可独立复核已缓存的包：摘要自洽、类别正确、无原字段。"""
        if not isinstance(snapshot, dict):
            return {"ok": False, "reason": "缓存格式无效"}
        computed = canonical_digest({"segments": snapshot.get("segments"), "index": snapshot.get("index")})
        if computed != snapshot.get("content_digest"):
            return {"ok": False, "reason": "内容摘要不一致"}
        if is_completion_record(snapshot):
            return {"ok": False, "reason": "缓存不是练习材料"}
        hits = find_forbidden(snapshot, self.forbidden_markers)
        if hits:
            return {"ok": False, "reason": "缓存混入未获准原字段"}
        return {"ok": True, "package_id": snapshot.get("package_id"), "digest": computed}

    def load(
        self, snapshot: dict[str, Any], *, permission: dict[str, Any]
    ) -> dict[str, Any]:
        report = self.verify_cache(snapshot)
        if not report.get("ok"):
            raise InvalidStateError(report.get("reason", "缓存不可加载"))
        assert_practice_package(snapshot)

        max_detail = permission.get("max_detail", DETAIL_COARSE)
        allowed_usages = set(permission.get("allowed_usages", []))
        allowed_effects = set(permission.get("allowed_deid_effects", ["strong", "moderate"]))
        max_rank = DETAIL_RANK.get(max_detail, 0)
        loaded: list[dict[str, Any]] = []
        for seg in snapshot.get("segments", []):
            if seg.get("usage") != USAGE_RETEACH or USAGE_RETEACH not in allowed_usages:
                continue
            detail = seg.get("detail")
            if detail not in DETAIL_RANK or DETAIL_RANK[detail] > max_rank:
                continue
            if seg.get("deid_effect") not in allowed_effects:
                continue
            loaded.append(deepcopy(seg))
        return {
            "loaded": True,
            "package_id": snapshot.get("package_id"),
            "not_a_completion_record": True,
            "segments": loaded,
            "count": len(loaded),
        }
