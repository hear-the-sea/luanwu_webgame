"""
Pytest 配置和共享 fixtures
"""

import ast
import itertools
import os
from pathlib import Path
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core.management import call_command
from django.db import transaction
from django.test import Client

from battle.models import TroopTemplate
from gameplay.constants import BuildingKeys
from gameplay.models import BuildingType, PlayerTroop
from gameplay.services.manor.core import ensure_manor
from gameplay.services.recruitment.templates import load_troop_templates
from tests.jail_persuasion.conftest import persuasion_world as persuasion_world  # noqa: F401

# 获取项目根目录
PROJECT_ROOT = Path(__file__).parent.parent


@pytest.fixture
def guest_hp_before_level_growth(monkeypatch):
    """旧数据迁移用例使用 0093 之前的生命口径，不受当前模型规则影响。"""
    monkeypatch.setattr(
        "guests.guest_rules.compute_guest_max_hp",
        lambda guest: max(200, int(guest.template.base_hp) + int(guest.hp_bonus) + int(guest.defense_stat) * 50),
    )


_ISOLATED_MEDIA_ROOT_COUNTER = itertools.count(1)


def _clear_default_storage_location_cache() -> None:
    from django.core.files.storage import default_storage
    from django.utils.functional import empty

    wrapped = default_storage._wrapped
    if wrapped is not empty:
        wrapped.__dict__.pop("base_location", None)
        wrapped.__dict__.pop("location", None)


@pytest.fixture(autouse=True)
def _isolate_media_root(tmp_path_factory, monkeypatch):
    """全局隔离测试 MEDIA_ROOT 与 WebP 路径解析缓存，防止用例污染仓库 media/ 目录。

    避免直接请求 pytest-django 的 ``settings`` fixture（其 override_settings 会在 teardown 中先于
    ``monkeypatch`` 还原 ``settings._wrapped``），防止使用 ``monkeypatch.setattr(settings, ..., raising=False)``
    注入未声明配置项的用例在 teardown 阶段抛出 ``AttributeError``；同时按需延迟创建目录并直接清理
    ``default_storage`` 缓存，避免在全量单测中为不触碰媒体的用例制造目录和广播信号开销。
    """
    from core.utils.image_utils import clear_preferred_webp_cache

    media_root = tmp_path_factory.getbasetemp() / f"isolated-media-{next(_ISOLATED_MEDIA_ROOT_COUNTER)}"
    monkeypatch.setattr(settings, "MEDIA_ROOT", media_root)
    _clear_default_storage_location_cache()
    clear_preferred_webp_cache()
    try:
        yield
    finally:
        _clear_default_storage_location_cache()
        clear_preferred_webp_cache()


@pytest.fixture(autouse=True)
def _reset_arena_creation_locks():
    """@pytest.mark.django_db 回滚外层事务时不触发 on_commit，逐测试清理竞技场建赛分布式锁防止串测。"""
    from django.core.cache import cache

    from gameplay.services.arena.coop_core import ARENA_COOP_RECRUITING_LOCK_KEY
    from gameplay.services.arena.core import ARENA_RECRUITING_LOCK_KEY
    from gameplay.services.arena.wheel_core import ARENA_WHEEL_REGISTRATION_LOCK_KEY

    lock_keys = (
        ARENA_RECRUITING_LOCK_KEY,
        ARENA_COOP_RECRUITING_LOCK_KEY,
        ARENA_WHEEL_REGISTRATION_LOCK_KEY,
    )

    def _clear() -> None:
        try:
            cache.delete_many(lock_keys)
        except Exception:
            pass

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _reset_rate_limit_buckets():
    """逐测试清理进程内限流降级桶及 LocMemCache 中的 rl:* 计数键，避免事务回滚复用 user_id 导致串测。"""
    from django.core.cache import caches
    from django.core.cache.backends.locmem import LocMemCache

    from core.utils.rate_limit import clear_local_rate_limit_fallback

    def _clear() -> None:
        clear_local_rate_limit_fallback()
        try:
            backend = caches["default"]
            if isinstance(backend, LocMemCache):
                with backend._lock:
                    rate_limit_keys = [
                        key for key in list(backend._cache) if ":rl:" in str(key) or str(key).startswith("rl:")
                    ]
                    for key in rate_limit_keys:
                        backend._delete(key)
        except Exception:
            pass

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _reset_bootstrap_catalog_cache():
    from gameplay.services.virtual_player_core.bootstrap_catalog import clear_bootstrap_catalog_cache

    clear_bootstrap_catalog_cache()
    yield
    clear_bootstrap_catalog_cache()


@pytest.fixture(autouse=True)
def _reset_gear_template_set_info_cache():
    """逐测试清理进程内装备套装与物品 effect_type ID 缓存，避免事务回滚或批量更新污染其他用例。"""
    from gameplay.utils.template_loader import clear_item_template_effect_type_cache
    from guests.utils.equipment_utils import clear_gear_template_set_info_cache

    clear_gear_template_set_info_cache()
    clear_item_template_effect_type_cache()
    yield
    clear_gear_template_set_info_cache()
    clear_item_template_effect_type_cache()


@pytest.fixture(autouse=True)
def _reset_stats_cache_circuit():
    from gameplay.selectors import stats

    stats._reset_stats_cache_circuit()
    yield
    stats._reset_stats_cache_circuit()


@pytest.fixture(autouse=True)
def _reset_guest_template_cache():
    """门客模板缓存只保存 key 列表，事务回滚不会还原，必须逐测试隔离。"""
    from battle.combatants_pkg.cache import clear_guest_template_cache

    def _clear() -> None:
        try:
            clear_guest_template_cache()
        except Exception:
            # 个别用例故意让 cache.delete 抛错；下个测试的 setup 会再次清理。
            pass

    _clear()
    yield
    _clear()


_REQUIRED_BUILDING_KEYS = (
    BuildingKeys.SILVER_VAULT,
    BuildingKeys.GRANARY,
    BuildingKeys.JUXIAN_ZHUANG,
    BuildingKeys.JIADING_FANG,
    BuildingKeys.YOUXIA_BAOTA,
    BuildingKeys.LIANGGONG_CHANG,
    BuildingKeys.FORGE,
)


def _run_project_command(command: str, /, **kwargs) -> None:
    original_cwd = os.getcwd()
    os.chdir(PROJECT_ROOT)
    try:
        call_command(command, **kwargs)
    finally:
        os.chdir(original_cwd)


def ensure_test_schema_ready() -> None:
    from django.db import connection

    if "django_migrations" not in connection.introspection.table_names():
        call_command("migrate", verbosity=0, interactive=False)


def ensure_troop_data_loaded() -> None:
    expected_keys = {
        str(entry.get("key") or "").strip()
        for entry in (load_troop_templates().get("troops") or ())
        if isinstance(entry, dict) and str(entry.get("key") or "").strip()
    }
    loaded_keys = set(TroopTemplate.objects.filter(key__in=expected_keys).values_list("key", flat=True))
    if expected_keys and loaded_keys == expected_keys:
        return
    _run_project_command("load_troop_templates", verbosity=0, skip_images=True)


def ensure_guest_data_loaded() -> None:
    from guests.models import GuestTemplate, RecruitmentPool

    if GuestTemplate.objects.exists() and RecruitmentPool.objects.exists():
        return
    _run_project_command("load_guest_templates", verbosity=0, skip_images=True)


def ensure_building_data_loaded() -> None:
    """Restore required building templates after transaction-isolated test flushes."""
    loaded_keys = set(BuildingType.objects.filter(key__in=_REQUIRED_BUILDING_KEYS).values_list("key", flat=True))
    if loaded_keys == set(_REQUIRED_BUILDING_KEYS):
        return
    _run_project_command("load_building_templates", verbosity=0)


def ensure_game_data_loaded() -> None:
    ensure_test_schema_ready()
    ensure_building_data_loaded()
    ensure_troop_data_loaded()
    ensure_guest_data_loaded()


def _env_services_enabled() -> bool:
    return os.environ.get("DJANGO_TEST_USE_ENV_SERVICES", "0") == "1"


def _real_service_gate_hint() -> str:
    return "Run `DJANGO_TEST_USE_ENV_SERVICES=1 make test-integration` or `make test-real-services`."


def _gate_outcome(message: str, *, strict: bool) -> None:
    detailed_message = f"{message}. {_real_service_gate_hint()}"
    if strict:
        pytest.fail(detailed_message, pytrace=False)
    pytest.skip(detailed_message)


def _test_gate_mode() -> str:
    if _env_services_enabled():
        return "real-external-services"
    return getattr(settings, "TEST_GATE_MODE", "hermetic")


def _test_gate_description(mode: str) -> str:
    if mode == "real-external-services":
        return "Real external-service semantics (non-hermetic dependencies)."
    return getattr(
        settings,
        "TEST_GATE_DESCRIPTION",
        "Hermetic rapid gate (SQLite, LocMem cache, InMemoryChannelLayer, memory Celery).",
    )


def _markexpr_explicitly_selects_integration(markexpr: str) -> bool:
    """Return True when the marker expression positively selects integration tests.

    `pytest -m "not integration and not evidence"` must stay on the hermetic gate and should not
    be treated as an explicit request for real external services.
    """
    expression = (markexpr or "").strip()
    if not expression:
        return False

    try:
        parsed = ast.parse(expression, mode="eval")
    except SyntaxError:
        return False

    def _has_positive_integration(node: ast.AST, *, positive: bool = True) -> bool:
        if isinstance(node, ast.Name):
            return positive and node.id == "integration"

        if isinstance(node, ast.Call):
            return _has_positive_integration(node.func, positive=positive)

        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return _has_positive_integration(node.operand, positive=not positive)

        if isinstance(node, ast.BoolOp):
            return any(_has_positive_integration(value, positive=positive) for value in node.values)

        if isinstance(node, ast.Expression):
            return _has_positive_integration(node.body, positive=positive)

        return False

    return _has_positive_integration(parsed)


def _should_fail_for_missing_env_services(config, items) -> bool:
    if _env_services_enabled():
        return False

    integration_items = [item for item in items if item.get_closest_marker("integration") is not None]
    if not integration_items:
        return False

    markexpr = str(getattr(getattr(config, "option", None), "markexpr", "") or "").strip()
    if _markexpr_explicitly_selects_integration(markexpr):
        return True

    return len(integration_items) == len(items)


def _require_non_sqlite_database(settings, *, strict: bool) -> None:
    db_engine = str(settings.DATABASES["default"].get("ENGINE", ""))
    if "sqlite" in db_engine:
        _gate_outcome("integration tests require non-sqlite database backend", strict=strict)


def _require_external_cache_backend(settings, cache, *, strict: bool) -> None:
    cache_backend = str(settings.CACHES["default"].get("BACKEND", "")).lower()
    if "locmem" in cache_backend:
        _gate_outcome("integration tests require external cache backend", strict=strict)

    probe_key = "integration:services:probe"
    try:
        cache.set(probe_key, "1", timeout=5)
        if cache.get(probe_key) != "1":
            _gate_outcome(
                "integration tests require a writable external cache backend",
                strict=strict,
            )
        cache.delete(probe_key)
    except Exception as exc:
        _gate_outcome(
            f"integration tests require reachable external cache backend: {exc}",
            strict=strict,
        )


def _require_external_channel_layer(settings, channel_layer, *, strict: bool) -> None:
    default_layer = settings.CHANNEL_LAYERS.get("default", {})
    backend = str(default_layer.get("BACKEND", "")).lower()
    if "inmemory" in backend:
        _gate_outcome("integration tests require external channel layer backend", strict=strict)
    if channel_layer is None:
        _gate_outcome("integration tests require configured channel layer", strict=strict)

    try:
        channel_name = async_to_sync(channel_layer.new_channel)("integration.probe.")
        payload = {"type": "integration.probe", "value": "ok"}
        async_to_sync(channel_layer.send)(channel_name, payload)
        received = async_to_sync(channel_layer.receive)(channel_name)
        if received != payload:
            _gate_outcome(
                "integration tests require reliable external channel layer backend",
                strict=strict,
            )
    except Exception as exc:
        _gate_outcome(
            f"integration tests require reachable external channel layer backend: {exc}",
            strict=strict,
        )


def _require_external_celery_broker(celery_app, *, strict: bool) -> None:
    broker_url = str(getattr(celery_app.conf, "broker_url", "") or "")
    result_backend = str(getattr(celery_app.conf, "result_backend", "") or "")
    if not broker_url or broker_url.startswith("memory://"):
        _gate_outcome("integration tests require external Celery broker", strict=strict)
    if result_backend.startswith("cache+memory://"):
        _gate_outcome("integration tests require external Celery result backend", strict=strict)

    try:
        with celery_app.connection() as connection:
            connection.ensure_connection(max_retries=1)
    except Exception as exc:
        _gate_outcome(f"integration tests require reachable Celery broker: {exc}", strict=strict)


@pytest.fixture(scope="function")
def game_data(django_db_setup, django_db_blocker):
    """Load shared game templates used by integration-style tests.

    Notes:
    - Not autouse: avoids slowing down unit-like tests.
    - Uses `skip_images=True` to keep tests fast and hermetic.
    """
    with django_db_blocker.unblock():
        ensure_game_data_loaded()


@pytest.fixture(scope="function")
def mission_templates(django_db_setup, django_db_blocker):
    """
    在每个测试中加载任务模板（需要事务支持）
    """
    with django_db_blocker.unblock():
        _run_project_command("load_mission_templates", file="data/mission_templates.yaml", verbosity=0)


@pytest.fixture(scope="function")
def load_guest_data(django_db_setup, django_db_blocker):
    """Ensure guest templates and recruitment pools exist for transactional tests."""
    with django_db_blocker.unblock():
        ensure_guest_data_loaded()


@pytest.fixture(scope="function")
def load_troop_data(django_db_setup, django_db_blocker):
    """Ensure troop templates exist for transactional tests."""
    with django_db_blocker.unblock():
        ensure_troop_data_loaded()


@pytest.fixture(scope="function")
def manor_with_troops(django_user_model, django_db_blocker):
    """
    创建拥有基础护院的庄园和用户
    用于测试需要护院的场景（如出征）
    """
    from gameplay.services.manor.core import ensure_manor
    from guests.models import GuestTemplate

    user = django_user_model.objects.create_user(username="troop_player", password="pass123")
    manor = ensure_manor(user)

    # 需要解除数据库阻塞才能访问数据库
    with django_db_blocker.unblock():
        if not TroopTemplate.objects.exists():
            call_command("load_troop_templates", verbosity=0, skip_images=True)

        # 在事务外创建护院（使用 transaction.atomic 确保提交）
        common_troop_types = [
            "archer",
            "dao_jie",
            "qiang_ling",
            "jian_shi",
            "fist_master",
        ]

        with transaction.atomic():
            for troop_key in common_troop_types:
                troop_template = TroopTemplate.objects.filter(key=troop_key).first()
                if troop_template:
                    PlayerTroop.objects.get_or_create(
                        manor=manor,
                        troop_template=troop_template,
                        defaults={"count": 1000},
                    )

        # 确保至少有一个门客模板（用于测试）
        if not GuestTemplate.objects.exists():
            call_command("load_guest_templates", verbosity=0, skip_images=True)

    return manor


@pytest.fixture
def authenticated_client(django_user_model):
    """返回已登录的测试客户端。"""
    user = django_user_model.objects.create_user(username="testplayer", password="testpass123")
    client = Client()
    client.login(username="testplayer", password="testpass123")
    client.user = user
    return client


@pytest.fixture
def manor_with_user(authenticated_client):
    """返回带庄园的用户。"""
    manor = ensure_manor(authenticated_client.user)
    return manor, authenticated_client


@pytest.fixture
def user_factory(django_user_model):
    def _create_user(**overrides):
        username = overrides.pop("username", f"test_user_{uuid4().hex[:8]}")
        password = overrides.pop("password", "testpass123")
        return django_user_model.objects.create_user(username=username, password=password, **overrides)

    return _create_user


@pytest.fixture
def auth_client_factory(user_factory):
    def _create_client(**user_overrides):
        user = user_factory(**user_overrides)
        client = Client()
        assert client.login(
            username=user.username,
            password=user_overrides.get("password", "testpass123"),
        )
        client.user = user
        return client, user

    return _create_client


@pytest.fixture
def manor_factory(user_factory):
    def _create_manor(**user_overrides):
        ensure_building_data_loaded()
        user = user_factory(**user_overrides)
        manor = ensure_manor(user)
        return manor, user

    return _create_manor


@pytest.fixture(scope="session")
def require_env_services():
    """Validate integration external services; strict-fail when explicit real-service gate is enabled."""
    if not _env_services_enabled():
        pytest.skip(f"integration tests require DJANGO_TEST_USE_ENV_SERVICES=1. {_real_service_gate_hint()}")

    from django.conf import settings
    from django.core.cache import cache

    from config.celery import app as celery_app

    _require_non_sqlite_database(settings, strict=True)
    _require_external_cache_backend(settings, cache, strict=True)
    _require_external_channel_layer(settings, get_channel_layer(), strict=True)
    _require_external_celery_broker(celery_app, strict=True)


@pytest.fixture(autouse=True)
def _guard_integration_services(request):
    """Route every integration-marked test through the external-service gate."""
    if request.node.get_closest_marker("integration") is not None:
        request.getfixturevalue("require_env_services")


def pytest_collection_modifyitems(config, items):
    """Fail early when the selected test set explicitly requires external services."""
    if _should_fail_for_missing_env_services(config, items):
        raise pytest.UsageError(
            f"integration tests require DJANGO_TEST_USE_ENV_SERVICES=1. {_real_service_gate_hint()}"
        )


def pytest_report_header(config):
    gate_mode = _test_gate_mode()
    if gate_mode == "real-external-services":
        return (
            "Test gate: real external-service semantics (DJANGO_TEST_USE_ENV_SERVICES=1). "
            "Use 'make test-real-services' to run this gate."
        )

    description = _test_gate_description(gate_mode)
    return f"Test gate: {description}. Run 'make test-real-services' for real external services."
