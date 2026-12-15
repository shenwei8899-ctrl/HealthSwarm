"""人群慢病适配、双层限制解析、分桶大模型编排、个人替代菜与自动重发起全链路单测。"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from yuxi.services import exclusive_llm_planner as planner
from yuxi.services import exclusive_plan_service as plan_service
from yuxi.services import exclusive_plan_tasks as tasks
from yuxi.services import exclusive_reference_plan as reference
from yuxi.services.health_vision_types import HealthVisionError
from yuxi.services.reference_food_restrictions import (
    extract_descriptive_guidance,
    extract_doctor_restriction_terms,
    resolve_reference_food_restrictions,
    split_restriction_terms,
    text_restriction_conflict,
)
from yuxi.services.reference_meal_plan_service import checked_reference_meals
from yuxi.services.reference_meal_plan_types import ReferenceMeal, ReferenceSelection
from yuxi.services.reference_recipe_index import prepare_reference_documents
from yuxi.services.reference_recipe_variety import candidate_priority, variety_context
from yuxi.utils.datetime_utils import utc_now_naive


def test_compound_splitting_and_false_positive_guards():
    assert split_restriction_terms("对花生、牛奶和含甲壳类过敏", "allergens") == ["花生", "牛奶", "含甲壳类"]
    assert split_restriction_terms("不吃牛肉，且不能有坚果/香菜", "avoidances") == ["牛肉", "坚果", "香菜"]
    assert extract_doctor_restriction_terms("低盐低脂饮食，规律进餐；忌食海鲜、辛辣，避免生食") == ["海鲜", "辛辣"]

    # 防误杀检查
    assert text_restriction_conflict("红烧茄子 eggplant 200g", ["含蛋"]) is False
    assert text_restriction_conflict("水煮鸡蛋 2 eggs", ["含蛋"]) is True
    assert text_restriction_conflict("椰奶西米露 coconut milk, peanut butter, soy milk", ["含乳"]) is False
    assert text_restriction_conflict("鲜奶燕麦 milk 200ml", ["含乳"]) is True
    assert text_restriction_conflict("肉豆蔻烤南瓜 nutmeg and butternut squash", ["含坚果"]) is False
    assert text_restriction_conflict("腰果虾仁 cashews 30g", ["含坚果"]) is True
    assert (
        text_restriction_conflict("荞麦面与玉米淀粉 buckwheat noodles, cornstarch, rice noodles", ["麸质谷物"]) is False
    )
    assert text_restriction_conflict("全麦意面 whole wheat pasta", ["麸质谷物"]) is True
    assert text_restriction_conflict("彩椒炒鸡丁 sweet bell pepper", ["辛辣"]) is False
    assert text_restriction_conflict("小米椒炒肉 jalapeno chili", ["辛辣"]) is True
    assert text_restriction_conflict("鱼香茄子（猪肉末、茄子）", ["海鲜"]) is False
    assert text_restriction_conflict("清蒸三文鱼 salmon fillet", ["海鲜"]) is True

    # 大豆过敏额外拦截酱油，一般忌口仅拦豆制品
    assert text_restriction_conflict("清蒸鸡胸 生抽1勺 soy sauce", ["含大豆"], field="allergens") is True
    assert text_restriction_conflict("清蒸鸡胸 生抽1勺", ["豆制品"], field="avoidances") is False
    assert text_restriction_conflict("麻婆豆腐 tofu 200g", ["豆制品"], field="avoidances") is True


def test_population_and_chronic_condition_soft_ranking_matrix():
    sel = {"family_id": "fam-1", "plan_date": "2026-12-03"}

    diabetic = variety_context([], sel, [{"conditions": ["糖尿病"], "goals": ["控糖"], "dietary": {}}])
    assert candidate_priority(set(), "清蒸鲈鱼配糙米西兰花", diabetic) > candidate_priority(
        set(), "糖醋排骨配蜂蜜冰糖", diabetic
    )

    hypertensive = variety_context([], sel, [{"conditions": ["高血压"], "goals": ["控压"], "dietary": {}}])
    assert candidate_priority(set(), "白灼菠菜香菇", hypertensive) > candidate_priority(
        set(), "腊肉炒咸菜豆瓣酱", hypertensive
    )

    gout = variety_context([], sel, [{"conditions": ["高尿酸／痛风"], "goals": ["低嘌呤"], "dietary": {}}])
    assert candidate_priority(set(), "西葫芦炒鸡蛋", gout) > candidate_priority(set(), "浓肉汤煮蛤蜊猪肝", gout)

    elder_child = variety_context(
        [], sel, [{"age_band": "65岁及以上", "dietary": {}}, {"age_band": "3–5岁", "dietary": {}}]
    )
    assert candidate_priority(set(), "肉末蒸蛋羹软烂清淡", elder_child) > candidate_priority(
        set(), "麻辣朝天椒整粒花生", elder_child
    )


@pytest.mark.asyncio
async def test_checked_reference_meals_and_validate_day_support_alternative_for(monkeypatch):
    fish_md = "# 清蒸鲈鱼\n## 食材\n- 鲈鱼300克\n## 做法\n1. 清蒸至熟。"
    tofu_md = "# 番茄豆腐\n## 食材\n- 豆腐200克\n- 番茄100克\n## 做法\n1. 炖煮至熟。"
    veg_md = "# 清炒菠菜\n## 食材\n- 菠菜200克\n## 做法\n1. 快炒出锅。"
    oat_md = "# 燕麦鸡蛋羹\n## 食材\n- 燕麦50克\n- 鸡蛋1个\n## 做法\n1. 蒸熟。"
    yam_md = "# 山药瘦肉粥\n## 食材\n- 山药100克\n- 猪肉50克\n## 做法\n1. 煮熟。"
    chk_md = "# 香菇蒸鸡\n## 食材\n- 鸡肉200克\n- 香菇50克\n## 做法\n1. 蒸熟。"
    cab_md = "# 清炒白菜\n## 食材\n- 大白菜200克\n## 做法\n1. 炒熟。"

    raw_docs = {
        "fish": fish_md,
        "tofu": tofu_md,
        "veg": veg_md,
        "oat": oat_md,
        "yam": yam_md,
        "chk": chk_md,
        "cab": cab_md,
    }
    docs_map = {}
    for fid, md in raw_docs.items():
        docs_map[(fid, f"{fid}-c")] = {
            "file_id": fid,
            "chunk_id": f"{fid}-c",
            "kb_id": "kb",
            "filename": f"家常菜谱_{fid}.md",
            "file_hash": f"h-{fid}",
            "chunks_hash": f"ch-{fid}",
            "content": md,
        }

    dad_id, mom_id, fam_id = str(uuid4()), str(uuid4()), str(uuid4())
    members = [
        {"id": dad_id, "name": "爸爸", "avoidances": []},
        {"id": mom_id, "name": "妈妈", "avoidances": ["海鲜"]},
    ]
    monkeypatch.setattr(
        "yuxi.services.reference_food_restrictions.lookup_restriction_ingredients", AsyncMock(return_value={})
    )
    rules = await resolve_reference_food_restrictions(members)

    from yuxi.services.reference_recipe_matching import parse_reference_recipe

    def make_dish(fid, *, with_source=True, **extra):
        parsed = parse_reference_recipe(raw_docs[fid])
        base = {
            "file_id": fid,
            "chunk_id": f"{fid}-c",
            "name": parsed.name,
            "ingredients": list(parsed.ingredients),
            "steps": list(parsed.steps),
            **extra,
        }
        if with_source:
            base["source"] = {
                k: docs_map[(fid, f"{fid}-c")][k]
                for k in ("file_id", "chunk_id", "kb_id", "filename", "file_hash", "chunks_hash")
            }
        return base

    # 无替代菜时，妈妈忌口海鲜会拦截共用清蒸鲈鱼
    draft_no_alt = SimpleNamespace(
        meals=[
            ReferenceMeal.model_validate(
                {
                    "meal_type": "lunch",
                    "dishes": [
                        make_dish("fish", with_source=False),
                        make_dish("veg", with_source=False),
                        make_dish("cab", with_source=False),
                    ],
                }
            )
        ]
    )
    with pytest.raises(HealthVisionError, match="reference_restriction_conflict"):
        checked_reference_meals(draft_no_alt, docs_map, members, food_restrictions=rules)

    # 配置妈妈的 alternative_for 替代清蒸鲈鱼后，校验通过且保留替代字段
    entry = {
        "mode": "reference",
        "day": {"day_no": 1, "plan_date": "2026-12-03"},
        "procurement": {"pricing": {"matched_subtotal_cent": None}, "purchase_gaps": []},
        "meals": [
            {"meal_type": "breakfast", "dishes": [make_dish("oat"), make_dish("yam")]},
            {
                "meal_type": "lunch",
                "dishes": [
                    make_dish("fish"),
                    make_dish("veg"),
                    make_dish("cab"),
                    make_dish("tofu", alternative_for=[mom_id], replaces_file_id="fish"),
                ],
            },
            {"meal_type": "dinner", "dishes": [make_dish("chk"), make_dish("veg"), make_dish("cab")]},
        ],
    }
    monkeypatch.setattr(reference, "recipe_document", AsyncMock(side_effect=lambda _, fid, cid: docs_map[(fid, cid)]))
    ctx = {
        "selection": ReferenceSelection(
            family_id=fam_id, plan_date=date(2026, 12, 3), participant_ids=[dad_id, mom_id]
        ),
        "current": {"members": members, "food_restrictions": rules, "memory_restrictions": []},
        "verified_documents": {},
    }
    checked = await reference.validate_reference_day(None, ctx, entry)
    lunch_dishes = next(m["dishes"] for m in checked if m["meal_type"] == "lunch")
    alt_dish = next(d for d in lunch_dishes if d["file_id"] == "tofu")
    assert alt_dish["alternative_for"] == [mom_id]
    assert alt_dish["replaces_file_id"] == "fish"

    # 验证阶段 4 预览投影透传 alternative_for_names 与 replaces_recipe_name
    row = SimpleNamespace(
        id="grp-1",
        selection={"plan_date": "2026-12-03"},
        status="ready",
        policy=plan_service.PREVIEW_POLICY,
        progress={"tiers": {"standard": [{**entry, "meals": checked} for _ in range(7)]}},
        updated_at=utc_now_naive(),
    )
    row.progress["tiers"]["standard"] = [
        {**entry, "day": {"day_no": idx + 1, "plan_date": f"2026-12-0{idx + 3}"}, "meals": checked} for idx in range(7)
    ]
    sources = {"members": {"h-dad": {"id": dad_id, "name": "爸爸"}, "h-mom": {"id": mom_id, "name": "妈妈"}}}
    preview = plan_service.project_preview(row, "standard", sources, current=ctx["current"])
    projected_alt = next(m for m in preview["days"][0]["meals"] if m["recipe_name"] == "番茄豆腐")
    assert projected_alt["alternative_for"] == [mom_id]
    assert projected_alt["alternative_for_names"] == ["妈妈"]
    assert projected_alt["replaces_recipe_name"] == "清蒸鲈鱼"


@pytest.mark.asyncio
async def test_llm_planner_repairs_invalid_slots_and_pairs_missing_alternatives(monkeypatch):
    rows = []
    dad_id, mom_id, fam_id = str(uuid4()), str(uuid4()), str(uuid4())
    # 准备充足的全员安全菜 + 1 道对妈妈忌口冲突的海鲜菜
    rows.append(
        ("sea-1", "kb", "家常菜谱_清蒸鲈鱼.md", "h0", "c0", "# 清蒸鲈鱼\n## 食材\n- 鲈鱼300克\n## 做法\n1. 清蒸。")
    )
    for i in range(12):
        rows.append(
            (
                f"bf-{i}",
                "kb",
                f"家常菜谱_燕麦鸡蛋羹{i}.md",
                f"hb{i}",
                f"cb{i}",
                f"# 燕麦鸡蛋羹{i}\n## 食材\n- 燕麦40克\n- 鸡蛋1个\n## 做法\n1. 煮熟。",
            )
        )
        rows.append(
            (
                f"pr-{i}",
                "kb",
                f"家常菜谱_香菇蒸鸡{i}.md",
                f"hp{i}",
                f"cp{i}",
                f"# 香菇蒸鸡{i}\n## 食材\n- 鸡胸肉200克\n- 香菇50克\n## 做法\n1. 清蒸。",
            )
        )
        rows.append(
            (
                f"vg-{i}",
                "kb",
                f"家常菜谱_清炒西兰花{i}.md",
                f"hv{i}",
                f"cv{i}",
                f"# 清炒西兰花{i}\n## 食材\n- 西兰花200克\n## 做法\n1. 清炒。",
            )
        )
    documents = prepare_reference_documents(rows)
    members = [
        {
            "id": dad_id,
            "name": "爸爸",
            "relation": "本人",
            "age_band": "18–64岁",
            "conditions": ["高血压"],
            "goals": ["控压"],
            "dietary": {},
        },
        {
            "id": mom_id,
            "name": "妈妈",
            "relation": "妻子",
            "age_band": "18–64岁",
            "conditions": [],
            "goals": ["减脂"],
            "avoidances": ["海鲜"],
            "dietary": {},
        },
    ]
    monkeypatch.setattr(
        "yuxi.services.reference_food_restrictions.lookup_restriction_ingredients", AsyncMock(return_value={})
    )
    food_restrictions = await resolve_reference_food_restrictions(members)
    plan_ctx = {
        "mode": "reference",
        "selection": ReferenceSelection(
            family_id=fam_id, plan_date=date(2026, 12, 3), participant_ids=[dad_id, mom_id]
        ),
        "current": {
            "members": members,
            "food_restrictions": food_restrictions,
            "memory_restrictions": ["平时喜欢清淡"],
            "descriptive_guidance": extract_descriptive_guidance(members, ["平时喜欢清淡"]),
        },
        "meal_plan_model": "synthetic/model",
        "translations_by_key": {},
        "documents": documents,
    }

    # 模拟模型返回：第1天午餐选了 sea-1 但漏配了妈妈的 alternative_for，且塞了一个不存在的 hallucinated-id；其余天省略
    fake_llm_output = {
        "days": [
            {
                "day_no": 1,
                "meals": [
                    {"meal_type": "breakfast", "dishes": [{"file_id": "bf-0"}, {"file_id": "hallucinated-id"}]},
                    {"meal_type": "lunch", "dishes": [{"file_id": "sea-1"}, {"file_id": "vg-0"}, {"file_id": "pr-0"}]},
                ],
            }
        ]
    }
    monkeypatch.setattr(planner, "call_json_model", AsyncMock(return_value=(fake_llm_output, {})))
    entries = await planner.plan_exclusive_tier_week(
        SimpleNamespace(task_id="t1"),
        plan_ctx,
        "standard",
        "标准型",
        (3000, 5000),
        "以适中食材费用为目标",
        "seed-1",
        {"items": [], "status": "unavailable"},
        day_count=7,
        authorize_fn=AsyncMock(),
        procurement_fn=reference.reference_procurement,
    )
    assert len(entries) == 7
    day1_lunch = next(m["dishes"] for m in entries[0]["meals"] if m["meal_type"] == "lunch")
    assert any(d["file_id"] == "sea-1" for d in day1_lunch)
    auto_alt = next(d for d in day1_lunch if d.get("replaces_file_id") == "sea-1")
    assert auto_alt["alternative_for"] == [mom_id]


@pytest.mark.asyncio
async def test_task_auto_requeues_up_to_twice_when_profile_changes_mid_generation(monkeypatch):
    fam_id, mem_id = str(uuid4()), str(uuid4())
    row = SimpleNamespace(
        id="grp-auto",
        actor_uid="u1",
        family_id=fam_id,
        attempt=0,
        basis_hash="old-hash",
        status="generating",
        selection={"plan_date": "2026-12-03"},
        sources={},
        policy=tasks.PREVIEW_POLICY,
        progress={"tiers": {}, "composition": "reference"},
        updated_at=utc_now_naive(),
    )

    class DummySessionCtx:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *args):
            return False

    published = []
    monkeypatch.setattr(tasks.pg_manager, "get_async_session_context", lambda: DummySessionCtx())
    monkeypatch.setattr(tasks, "owned_group", AsyncMock(return_value=row))
    monkeypatch.setattr(tasks, "require_service_notice", AsyncMock())
    monkeypatch.setattr(
        tasks,
        "exclusive_context",
        AsyncMock(
            return_value={
                "basis_hash": "new-hash-1",
                "selection": ReferenceSelection(
                    family_id=fam_id, plan_date=date(2026, 12, 3), participant_ids=[mem_id]
                ),
                "sources": {"members": {}},
            }
        ),
    )
    monkeypatch.setattr(
        tasks, "queue_exclusive_in_session", AsyncMock(side_effect=lambda _, r: f"task-attempt-{r.attempt}")
    )
    monkeypatch.setattr(
        "yuxi.services.task_service.tasker.publish", AsyncMock(side_effect=lambda t: published.append(t))
    )

    ctx = SimpleNamespace(
        payload={"uid": "u1", "family_id": fam_id, "group_id": "grp-auto", "attempt": 0},
        run_owned_transaction=lambda fn: fn(None, None),
    )
    res1 = await tasks.run_exclusive_plan(ctx)
    assert res1 == {"group_id": "grp-auto", "status": "requeued", "attempt": 1}
    assert row.progress["basis_recovery_count"] == 1
    assert published == ["task-attempt-1"]

    # 第二次再次变化：仍可自动重排队
    row.basis_hash = "stale-again"
    res2 = await tasks.run_exclusive_plan(ctx)
    assert res2 == {"group_id": "grp-auto", "status": "requeued", "attempt": 2}
    assert row.progress["basis_recovery_count"] == 2

    # 第三次超过上限 2 次：转为 failed 并抛出错误
    row.basis_hash = "stale-third"
    with pytest.raises(HealthVisionError, match="exclusive_sources_changed"):
        await tasks.run_exclusive_plan(ctx)
    assert row.status == "failed"
