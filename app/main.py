"""FastAPI 入口：REST 接口 + 静态前端。

路由一览（前端 static/app.js 与 tests/ 依赖这些路径）：
  基础信息
    GET    /api/status
    GET    /api/meta                            关系类型 / 图类型 / 节点种类 / 思考档位 / 学习者默认值 / 上限默认值 / origin 标签
    GET    /api/settings                        模型设置（接口地址 / 生成模型 / 思维链模型 / Key 是否已配置）
    PUT    /api/settings                        保存模型设置到 .env（{base_url?, model?, chain_model?, api_key?}；api_key 留空不修改）
  文件夹与脑图
    GET    /api/tree
    POST   /api/folders                        {name, parent_id?}
    PATCH  /api/folders/{id}                   {name?, parent_id?}
    DELETE /api/folders/{id}?confirm=true
    POST   /api/maps                           {title, folder_id?, description?}
    GET    /api/maps/{id}                      简介页数据（文档贡献、导入任务、分组、撤销状态、图类型与依据、学习者参数、上限、历史版本摘要）
    PATCH  /api/maps/{id}                      {title?, description?, folder_id?, graph_type?+type_confirm, learner_profile?, limits?}
    DELETE /api/maps/{id}?confirm=true         软删除（可 restore）
    POST   /api/maps/{id}/restore
    GET    /api/maps/{id}/graph                节点 / 关系 / 分组（refs 恒为空数组，保留字段兼容）+ graph_type/type_source/type_evidence/learner_profile/limits
    POST   /api/maps/{id}/regenerate           整图重新生成：重新抽取该图全部来源资料（kind=regenerate 的导入任务，确认后整图替换）{prompt?, graph_type?, learner_profile?, limits?, classification?, reasoning?}
    POST   /api/maps/{id}/undo
    POST   /api/maps/{id}/redo
  分类与导入任务（分类门禁 → 可断点续传抽取 → 上限暂停 → 审阅入库）
    POST   /api/classify                       {title?, text} → 规则/模型分类建议 {graph_type, confidence, evidence, mixed, alternatives, reason, source, suggested_type}
    POST   /api/imports                        multipart: file?, title?, prompt?, graph_type?, type_source?, classification?, learner_profile?, limits?, reasoning?, map_id? | new_map_title? + folder_id?
    POST   /api/imports/text                   json: {title?, text, prompt?, graph_type?, type_source?, classification?, learner_profile?, limits?, reasoning?, map_id? | new_map_title?, folder_id?}
    POST   /api/imports/sample                 json: {map_id? | new_map_title?, folder_id?}
    GET    /api/imports/{id}                   进度 / 提案 / 错误 / 分类依据 / 学习者参数 / 上限 / 暂停信息 / 生成档位 / 警告
    POST   /api/imports/{id}/resume            从断点继续
    POST   /api/imports/{id}/retry             清空检查点重来
    POST   /api/imports/{id}/confirm-type      {graph_type, learner_profile?, limits?, prompt?, reasoning?} 确认类型并开始抽取
    POST   /api/imports/{id}/resume-limit      {extra_cost?, extra_nodes?, stop?} 达到上限暂停后追加额度或停止
    POST   /api/imports/{id}/confirm           {concepts:[{name, definition?, context?, group?, node_kind?, role?, mastery?, alias?, origin?, evidence?}], relations:[{source, target, type, explanation?, origin?, evidence?}]} 入库到目标脑图
    DELETE /api/imports/{id}                   放弃未入库导入
  文档库
    GET    /api/documents
    GET    /api/documents/{id}                 文档详情 + 所有关联脑图
    GET    /api/documents/{id}/text            原文全文（供「查看原文」定位证据引文）
    POST   /api/documents/{id}/imports         把已有文档再导入到另一张脑图 {map_id? | new_map_title?, folder_id?, prompt?, graph_type?, type_source?, classification?, learner_profile?, limits?, reasoning?}
    DELETE /api/documents/{id}                 仅未关联脑图时可删
  图谱详情与 AI 讲解
    GET    /api/graph?map_id=                  兼容旧接口（默认第一张脑图）
    GET    /api/concepts/{id}                  含 entity / occurrences / alias / definition_custom / origin / evidence / related
    GET    /api/relations/{id}                 含 origin / evidence
    POST   /api/relations/{id}/thought-chain
    POST   /api/relations/{id}/causal-analysis
    POST   /api/relations/{id}/thought-chain/stream   SSE：data: {type: start|delta|done|error, ...}
    POST   /api/relations/{id}/causal-analysis/stream SSE：同上（start 带 node_ids / edge_ids 用于高亮）
  脑图编辑（全部记入撤销历史）
    POST   /api/maps/{id}/concepts             {name, definition?, context?, group_id?, x?, y?, entity_id?, alias?, node_kind?, mastery?}
    PATCH  /api/maps/{id}/concepts/{cid}       {name?, definition?, context?, group_id?, alias?, scope?, entity_id?, mastery?}
    GET    /api/maps/{id}/concepts/{cid}/delete-preview
    DELETE /api/maps/{id}/concepts/{cid}?confirm=true
    GET    /api/maps/{id}/entities             概念本体列表（含出现位置数）
    GET    /api/maps/{id}/entities/{eid}       本体详情与出现位置
    GET    /api/maps/{id}/entities/{eid}/delete-preview
    DELETE /api/maps/{id}/entities/{eid}?confirm=true
    POST   /api/maps/{id}/entity-merge-preview {source_id, target_id, collapse_same_group?}
    POST   /api/maps/{id}/entity-merge         同上（先自动保存 before_entity_merge 版本快照）
    POST   /api/maps/{id}/entity-split-preview {entity_id, occurrence_ids, name?}
    POST   /api/maps/{id}/entity-split         同上（先自动保存 before_entity_split 版本快照）
    POST   /api/maps/{id}/relations            {source_id, target_id, type, explanation?}
    PATCH  /api/maps/{id}/relations/{rid}      {type?, explanation?, curve?}
    GET    /api/maps/{id}/relations/{rid}/delete-preview
    DELETE /api/maps/{id}/relations/{rid}?confirm=true
    POST   /api/maps/{id}/groups               {name, hub_id?}
    POST   /api/maps/{id}/groups/materialize   {groups:[{name, node_ids, hub_id?}]}
    PATCH  /api/maps/{id}/groups/{gid}         {name?, hub_id?}
    GET    /api/maps/{id}/groups/{gid}/delete-preview
    DELETE /api/maps/{id}/groups/{gid}?confirm=true
    GET    /api/maps/{id}/documents/{doc_id}/removal-preview
    POST   /api/maps/{id}/documents/{doc_id}/remove?confirm=true
  生成档位与模型能力（v0.7：原解题接口已移除，/api/capabilities* 保留用于生成档位探测）
    GET    /api/models                         模型列表 {models, source(mock/remote/fallback), current, default, note?}
    GET    /api/capabilities?model=            思考强度能力 {model, levels{off/low/medium/high:{supported,reason,checked_at}}, probed, probed_at, hidden, mock, levels_order}（mock 下 hidden=true）
    POST   /api/capabilities                    {model, levels?} 读取缓存（不重新探测）
    POST   /api/capabilities/probe             {model, levels?} 逐档发极小请求探测并按 base_url+model 缓存
    POST   /api/capabilities/unlock            {model, level?} 解锁（清除）某档或全部缓存，供长按约 1 秒后重探
  AI 编辑（v0.7，详见 ai_edit_service.py）
    POST   /api/maps/{id}/ai/chat               {message, mode?, chat_id?, reasoning?, preview?} 非流式：提问（只读）或改图（原子操作批）
    POST   /api/maps/{id}/ai/chat/stream        同上 SSE：start / delta* / actions / done / error
    GET    /api/maps/{id}/ai/chats              按图保存的对话列表
    POST   /api/maps/{id}/ai/chats              {title?} 新建对话
    GET    /api/maps/{id}/ai/chats/{chat_id}    对话消息
    DELETE /api/maps/{id}/ai/chats/{chat_id}    删除对话
    POST   /api/maps/{id}/ai/undo               {edit_id} 撤销一次 AI 编辑（一步回到编辑前）
  局部重生成与变更预览（一律先生成提案，应用才落图并自动保存版本快照 + 撤销历史）
    POST   /api/maps/{id}/local-regen          {kind: concept_explain|concept_prereqs|group, target, instruction?} → 提案 {id, status, proposal{title, reason, summary{add,update,delete}, ops[], notes[]}, ...}
    GET    /api/local-regens/{id}              读取提案
    DELETE /api/local-regens/{id}              放弃提案（未应用时）
    POST   /api/local-regens/{id}/apply        应用提案：自动保存 before_local_regen 版本快照、记入撤销历史，返回 {applied, counts, notes, version, history, label, regen}
  合并与历史版本
    POST   /api/maps/{id}/merge-preview        {source_ids, use_ai?}
    POST   /api/maps/{id}/merge                {preview_id, selected_keys}
    GET    /api/maps/{id}/versions             历史版本列表
    POST   /api/maps/{id}/versions             {label?} 手动保存版本
    DELETE /api/maps/{id}/versions/{version_id}
    POST   /api/maps/{id}/versions/{version_id}/restore  恢复前自动备份再恢复
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import (__version__, ai_edit_service, capability_service, chain_service, classify_service, graph_service,
               import_service, local_regen_service, map_service, merge_service, parsers, settings_service)
from .config import SAMPLES_DIR, STATIC_DIR, get_settings
from .constants import (DEFAULT_MAX_COST, DEFAULT_MAX_NODES, GRAPH_TYPES, GRAPH_TYPE_LABELS, IMAGE_DOC_EXTENSIONS,
                        LEARNER_DEFAULTS, LEARNER_DETAILS, LEARNER_GOALS, LEARNER_STAGES, MAX_IMAGE_UPLOAD_BYTES,
                        MAX_UPLOAD_BYTES, NODE_KINDS, NODE_KIND_LABELS, ORIGIN_LABELS, REASONING_LEVELS,
                        REASONING_LEVEL_LABELS, RELATION_TYPES)
from . import map_store
from .db import get_db, init_db
from .errors import BadInput, Conflict, NotFound, UltimindError

logger = logging.getLogger("ultimind")

SAMPLE_FILE = SAMPLES_DIR / "认知负荷理论.txt"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    import_service.mark_all_interrupted_on_startup()
    yield


app = FastAPI(title="Ultimind", version=__version__, lifespan=lifespan)


# ---------------------------------------------------------------- 异常映射

@app.exception_handler(NotFound)
async def _handle_not_found(_: Request, exc: NotFound):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(BadInput)
async def _handle_bad_input(_: Request, exc: BadInput):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(Conflict)
async def _handle_conflict(_: Request, exc: Conflict):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


from . import llm  # noqa: E402


@app.exception_handler(llm.LLMError)
async def _handle_llm_error(_: Request, exc: llm.LLMError):
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(UltimindError)
async def _handle_domain_error(_: Request, exc: UltimindError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(Exception)
async def _handle_unexpected(_: Request, exc: Exception):
    logger.exception("未处理的异常")
    return JSONResponse(status_code=500, content={"detail": f"服务器内部错误：{exc}"})


# ---------------------------------------------------------------- 请求模型

class FolderCreate(BaseModel):
    name: str
    parent_id: int | None = None


class FolderPatch(BaseModel):
    name: str | None = None
    parent_id: int | None = None


class MapCreate(BaseModel):
    title: str
    folder_id: int | None = None
    description: str = ""


class MapPatch(BaseModel):
    title: str | None = None
    description: str | None = None
    folder_id: int | None = None
    graph_type: str | None = None
    type_confirm: bool = False
    learner_profile: dict | None = None
    limits: dict | None = None


class TextImportRequest(BaseModel):
    title: str = ""
    text: str
    prompt: str = ""
    map_id: int | None = None
    new_map_title: str | None = None
    folder_id: int | None = None
    graph_type: str | None = None
    type_source: str | None = None
    classification: dict | None = None
    learner_profile: dict | None = None
    limits: dict | None = None
    reasoning: str | None = None


class SampleImportRequest(BaseModel):
    map_id: int | None = None
    new_map_title: str | None = None
    folder_id: int | None = None
    graph_type: str = "knowledge"
    learner_profile: dict | None = None
    limits: dict | None = None


class ClassifyRequest(BaseModel):
    title: str = ""
    text: str = ""


class ConfirmTypeRequest(BaseModel):
    graph_type: str
    learner_profile: dict | None = None
    limits: dict | None = None
    prompt: str | None = None
    reasoning: str | None = None


class ResumeLimitRequest(BaseModel):
    extra_cost: float | None = None
    extra_nodes: int | None = None
    stop: bool = False


class ConceptIn(BaseModel):
    name: str
    definition: str = ""
    context: str = ""
    group: str = ""
    node_kind: str | None = None
    role: str | None = None
    mastery: str | None = None
    alias: str | None = None
    origin: str | None = None
    evidence: list[dict] | None = None


class RelationIn(BaseModel):
    source: str
    target: str
    type: str
    explanation: str = ""
    origin: str | None = None
    evidence: list[dict] | None = None


class ConfirmRequest(BaseModel):
    concepts: list[ConceptIn] = Field(default_factory=list)
    relations: list[RelationIn] = Field(default_factory=list)


class GenerateRequest(BaseModel):
    force: bool = False


class ConceptCreate(BaseModel):
    name: str = ""
    definition: str = ""
    context: str = ""
    group_id: int | None = None
    x: float | None = None
    y: float | None = None
    entity_id: int | None = None
    alias: str | None = None
    node_kind: str = "concept"
    mastery: str = ""


class ConceptPatch(BaseModel):
    name: str | None = None
    definition: str | None = None
    context: str | None = None
    group_id: int | None = None
    alias: str | None = None
    scope: str | None = None
    entity_id: int | None = None
    mastery: str | None = None


class RelationCreate(BaseModel):
    source_id: int
    target_id: int
    type: str
    explanation: str = ""


class RelationPatch(BaseModel):
    type: str | None = None
    explanation: str | None = None
    curve: float | None = None


class GroupCreate(BaseModel):
    name: str
    hub_id: int | None = None


class GroupPatch(BaseModel):
    name: str | None = None
    hub_id: int | None = None


class MaterializeRequest(BaseModel):
    groups: list[dict] = Field(default_factory=list)


class DocumentImportRequest(BaseModel):
    map_id: int | None = None
    new_map_title: str | None = None
    folder_id: int | None = None
    prompt: str = ""
    graph_type: str | None = None
    type_source: str | None = None
    classification: dict | None = None
    learner_profile: dict | None = None
    limits: dict | None = None
    reasoning: str | None = None


class EntityMergeRequest(BaseModel):
    source_id: int
    target_id: int
    collapse_same_group: bool = True


class EntitySplitRequest(BaseModel):
    entity_id: int
    occurrence_ids: list[int] = Field(default_factory=list)
    name: str | None = None


class VersionCreateRequest(BaseModel):
    label: str = ""


class CapabilityRequest(BaseModel):
    model: str | None = None
    levels: list[str] | None = None
    level: str | None = None


class LocalRegenRequest(BaseModel):
    kind: str
    target: dict | None = None
    instruction: str = ""


class RemoveRequest(BaseModel):
    confirm: bool = False


class MergePreviewRequest(BaseModel):
    source_ids: list[int] = Field(default_factory=list)
    use_ai: bool = True


class MergeApplyRequest(BaseModel):
    preview_id: int
    selected_keys: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- 基础信息

@app.get("/api/status")
def read_status():
    from .config import get_settings
    settings = get_settings()
    return {
        "app": "ultimind",
        "version": __version__,
        "mode": "mock" if settings.mock else "live",
        "model": settings.model,
        "chain_model": settings.chain_model,
        "vision_model": settings.vision_model,
        "base_url": settings.base_url,
        "key_configured": bool(settings.api_key),
    }


@app.get("/api/meta")
def read_meta():
    settings = get_settings()
    return {
        "version": __version__,
        "relation_types": RELATION_TYPES,
        "sample_available": SAMPLE_FILE.exists(),
        "graph_types": [{"key": g, "label": GRAPH_TYPE_LABELS[g]} for g in GRAPH_TYPES],
        "node_kinds": [{"key": k, "label": NODE_KIND_LABELS[k]} for k in NODE_KINDS],
        "reasoning_levels": [{"key": r, "label": REASONING_LEVEL_LABELS[r]} for r in REASONING_LEVELS],
        "learner_defaults": LEARNER_DEFAULTS,
        "learner_goals": list(LEARNER_GOALS),
        "learner_details": list(LEARNER_DETAILS),
        "learner_stages": list(LEARNER_STAGES),
        "default_max_nodes": DEFAULT_MAX_NODES,
        "default_max_cost": getattr(settings, "max_cost", DEFAULT_MAX_COST),
        "origin_labels": ORIGIN_LABELS,
    }


class SettingsPatch(BaseModel):
    base_url: str | None = None
    model: str | None = None
    chain_model: str | None = None
    api_key: str | None = None


@app.get("/api/settings")
def read_settings():
    return settings_service.get_public_settings()


@app.put("/api/settings")
def put_settings(request: SettingsPatch):
    return settings_service.update_settings(request.model_dump(exclude_unset=True))


# ---------------------------------------------------------------- 文件夹 / 脑图

@app.get("/api/tree")
def read_tree():
    import_service.reconcile_stale_running()
    return map_service.list_tree()


@app.post("/api/folders")
def create_folder(request: FolderCreate):
    return map_service.create_folder(request.name, request.parent_id)


@app.patch("/api/folders/{folder_id}")
def patch_folder(folder_id: int, request: FolderPatch):
    fields = request.model_dump(exclude_unset=True)
    return map_service.update_folder(
        folder_id,
        name=fields.get("name"),
        parent_id=fields.get("parent_id"),
        parent_set="parent_id" in fields,
    )


@app.delete("/api/folders/{folder_id}")
def remove_folder(folder_id: int, confirm: bool = False):
    return map_service.delete_folder(folder_id, confirm=confirm)


@app.post("/api/maps")
def create_map(request: MapCreate):
    return map_service.create_map(request.title, request.folder_id, request.description)


@app.get("/api/maps/{map_id}")
def read_map(map_id: int):
    import_service.reconcile_stale_running()
    return map_service.get_map(map_id)


@app.patch("/api/maps/{map_id}")
def patch_map(map_id: int, request: MapPatch):
    fields = request.model_dump(exclude_unset=True)
    if any(k in fields for k in ("title", "description", "folder_id")):
        result = map_service.update_map(
            map_id,
            title=fields.get("title"),
            description=fields.get("description"),
            folder_id=fields.get("folder_id"),
            folder_set="folder_id" in fields,
        )
    else:
        result = None
    if "graph_type" in fields and fields["graph_type"] is not None:
        result = map_service.set_map_type(map_id, fields["graph_type"], confirm=bool(fields.get("type_confirm")))
    if any(k in fields for k in ("learner_profile", "limits")):
        result = map_service.update_map_settings(
            map_id,
            learner_profile=fields.get("learner_profile"),
            limits=fields.get("limits"),
        )
    return result if result is not None else map_service.get_map(map_id)


@app.delete("/api/maps/{map_id}")
def remove_map(map_id: int, confirm: bool = False):
    return map_service.delete_map(map_id, confirm=confirm)


@app.post("/api/maps/{map_id}/restore")
def restore_map(map_id: int):
    return map_service.restore_map(map_id)


class RegenerateRequest(BaseModel):
    prompt: str = ""
    graph_type: str | None = None
    learner_profile: dict | None = None
    limits: dict | None = None
    type_source: str | None = None
    reasoning: str | None = None


@app.post("/api/maps/{map_id}/regenerate")
async def regenerate_map(map_id: int, background_tasks: BackgroundTasks, request: RegenerateRequest | None = None):
    """整图重新生成：用这张脑图关联的全部来源资料重新抽取，审阅确认后整图替换（可撤销）。"""
    req = request or RegenerateRequest()
    payload = await run_in_threadpool(
        import_service.create_regenerate, map_id, prompt=req.prompt,
        graph_type=req.graph_type, learner_profile=req.learner_profile,
        limits=req.limits, type_source=req.type_source, reasoning=req.reasoning,
    )
    background_tasks.add_task(import_service.run_import_job, payload["import_id"])
    return payload


@app.get("/api/maps/{map_id}/graph")
def read_map_graph(map_id: int):
    return graph_service.get_graph(map_id)


@app.post("/api/maps/{map_id}/undo")
def undo_map(map_id: int):
    with get_db() as conn:
        result = map_store_undo(conn, map_id)
    return result


@app.post("/api/maps/{map_id}/redo")
def redo_map(map_id: int):
    with get_db() as conn:
        result = map_store_redo(conn, map_id)
    return result


def map_store_undo(conn, map_id: int):
    from . import map_store
    graph_service._require_map(conn, map_id)
    state = map_store.history_state(conn, map_id)
    if not state["can_undo"]:
        raise Conflict("没有可以撤销的操作")
    result = map_store.undo(conn, map_id)
    if result is None:
        raise Conflict("没有可以撤销的操作")
    return {"ok": True, **result}


def map_store_redo(conn, map_id: int):
    from . import map_store
    graph_service._require_map(conn, map_id)
    state = map_store.history_state(conn, map_id)
    if not state["can_redo"]:
        raise Conflict("没有可以重做的操作")
    result = map_store.redo(conn, map_id)
    if result is None:
        raise Conflict("没有可以重做的操作")
    return {"ok": True, **result}


# ---------------------------------------------------------------- 导入任务

def _derive_title(title: str, fallback: str) -> str:
    title = " ".join((title or "").split())
    return (title or fallback or "未命名资料")[:80]


def _form_json(raw: str, label: str) -> dict | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        raise BadInput(f"{label}格式不合法")
    if not isinstance(value, dict):
        raise BadInput(f"{label}格式不合法")
    return value


def _form_bool(raw: str, default: bool = True) -> bool:
    text = (raw or "").strip().lower()
    if not text:
        return default
    return text in ("1", "true", "yes", "on")


@app.post("/api/classify")
async def classify_text(request: ClassifyRequest):
    """只做资料类型分类（返回类型 / 置信度 / 依据 / 混合提示），不创建任务、不启动抽取。"""
    text = (request.text or "").strip()
    if not text:
        raise BadInput("请提供要分类的资料文本")
    return await run_in_threadpool(classify_service.classify, request.title, text)


@app.post("/api/imports")
async def create_import_upload(
    background_tasks: BackgroundTasks,
    file: UploadFile | None = File(None),
    title: str = Form(""),
    prompt: str = Form(""),
    map_id: str = Form(""),
    new_map_title: str = Form(""),
    folder_id: str = Form(""),
    graph_type: str = Form(""),
    type_source: str = Form(""),
    classification: str = Form(""),
    learner_profile: str = Form(""),
    limits: str = Form(""),
    reasoning: str = Form(""),
):
    if file is None:
        raise BadInput("请选择要上传的文件（或改用粘贴文本导入）")
    data = await file.read()
    if not data:
        raise BadInput("文件内容为空")
    filename = Path(file.filename or "未命名").name
    limit = MAX_IMAGE_UPLOAD_BYTES if Path(filename).suffix.lower() in IMAGE_DOC_EXTENSIONS else MAX_UPLOAD_BYTES
    if len(data) > limit:
        raise BadInput(f"文件过大（超过 {limit // (1024 * 1024)} MB），请压缩或拆分后再导入")
    text = await run_in_threadpool(parsers.extract_text, filename, data)
    doc_title = _derive_title(title, Path(filename).stem)
    try:
        mid = int(map_id) if str(map_id).strip() else None
        fid = int(folder_id) if str(folder_id).strip() else None
    except ValueError:
        raise BadInput("目标脑图或文件夹参数不合法")
    payload = await run_in_threadpool(
        import_service.create_import, doc_title, filename, text,
        map_id=mid, new_map_title=(new_map_title or None), folder_id=fid, prompt=prompt,
        graph_type=(graph_type.strip() or None),
        type_source=(type_source.strip() or None),
        classification=_form_json(classification, "分类结果"),
        learner_profile=_form_json(learner_profile, "学习者参数"),
        limits=_form_json(limits, "生成上限"),
        reasoning=(reasoning.strip() or None),
    )
    if payload.get("status") == "queued":
        background_tasks.add_task(import_service.run_import_job, payload["import_id"])
    return payload


@app.post("/api/imports/text")
async def create_import_text(request: TextImportRequest, background_tasks: BackgroundTasks):
    raw = (request.text or "").strip()
    first_line = next((line.strip().lstrip("#").strip() for line in raw.splitlines() if line.strip()), "")
    doc_title = _derive_title(request.title, first_line[:30] or "粘贴的资料")
    payload = await run_in_threadpool(
        import_service.create_import, doc_title, "", raw,
        map_id=request.map_id, new_map_title=request.new_map_title, folder_id=request.folder_id,
        prompt=request.prompt, graph_type=(request.graph_type or None),
        type_source=request.type_source, classification=request.classification,
        learner_profile=request.learner_profile, limits=request.limits,
        reasoning=request.reasoning,
    )
    if payload.get("status") == "queued":
        background_tasks.add_task(import_service.run_import_job, payload["import_id"])
    return payload


@app.post("/api/imports/sample")
async def create_sample_import(background_tasks: BackgroundTasks, request: SampleImportRequest | None = None):
    if not SAMPLE_FILE.exists():
        raise NotFound("示例文件不存在")
    request = request or SampleImportRequest()
    text = SAMPLE_FILE.read_text(encoding="utf-8")
    payload = await run_in_threadpool(
        import_service.prepare_sample_import, SAMPLE_FILE.stem, SAMPLE_FILE.name, text,
        map_id=request.map_id, new_map_title=request.new_map_title, folder_id=request.folder_id,
        graph_type=request.graph_type or "knowledge",
        learner_profile=request.learner_profile, limits=request.limits,
    )
    if payload.get("already_exists"):
        return payload
    if payload.get("status") == "queued":
        background_tasks.add_task(import_service.run_import_job, payload["import_id"])
    return payload


@app.get("/api/imports/{import_id}")
def read_import(import_id: int):
    import_service.reconcile_stale_running()
    return import_service.get_import_bundle(import_id)


@app.post("/api/imports/{import_id}/resume")
async def resume_import(import_id: int, background_tasks: BackgroundTasks):
    bundle = await run_in_threadpool(import_service.resume_import, import_id)
    background_tasks.add_task(import_service.run_import_job, import_id)
    return bundle


@app.post("/api/imports/{import_id}/retry")
async def retry_import(import_id: int, background_tasks: BackgroundTasks):
    bundle = await run_in_threadpool(import_service.retry_import, import_id)
    background_tasks.add_task(import_service.run_import_job, import_id)
    return bundle


@app.post("/api/imports/{import_id}/confirm-type")
async def confirm_import_type(import_id: int, request: ConfirmTypeRequest, background_tasks: BackgroundTasks):
    """确认 / 修改分类结果与参数后启动抽取（未确认类型的任务不会自动开始）。"""
    bundle = await run_in_threadpool(
        import_service.confirm_type, import_id,
        graph_type=request.graph_type, learner_profile=request.learner_profile, limits=request.limits,
        prompt=request.prompt, reasoning=request.reasoning,
    )
    background_tasks.add_task(import_service.run_import_job, import_id)
    return bundle


@app.post("/api/imports/{import_id}/resume-limit")
async def resume_import_limit(import_id: int, background_tasks: BackgroundTasks,
                              request: ResumeLimitRequest | None = None):
    """上限暂停后：追加费用 / 概念数并继续（重新排队），或停止并用已完成片段进入审阅。"""
    req = request or ResumeLimitRequest()
    bundle = await run_in_threadpool(
        import_service.resume_limit, import_id,
        extra_cost=req.extra_cost, extra_nodes=req.extra_nodes, stop=req.stop,
    )
    if bundle.get("status") == "queued":
        background_tasks.add_task(import_service.run_import_job, import_id)
    return bundle


@app.post("/api/imports/{import_id}/confirm")
def confirm_import(import_id: int, request: ConfirmRequest):
    return import_service.confirm_import(import_id, request.model_dump())


@app.delete("/api/imports/{import_id}")
def discard_import(import_id: int):
    return import_service.discard_import(import_id)


# ---------------------------------------------------------------- 文档库

@app.get("/api/documents")
def list_documents():
    import_service.reconcile_stale_running()
    return {"documents": import_service.list_documents()}


@app.get("/api/documents/{document_id}")
def read_document(document_id: int):
    return import_service.get_document_detail(document_id)


@app.get("/api/documents/{document_id}/text")
def read_document_text(document_id: int):
    return import_service.get_document_text(document_id)


@app.post("/api/documents/{document_id}/imports")
async def add_document_import(document_id: int, request: DocumentImportRequest, background_tasks: BackgroundTasks):
    payload = await run_in_threadpool(
        import_service.add_document_import, document_id,
        map_id=request.map_id, new_map_title=request.new_map_title, folder_id=request.folder_id,
        prompt=request.prompt, graph_type=(request.graph_type or None),
        type_source=request.type_source, classification=request.classification,
        learner_profile=request.learner_profile, limits=request.limits,
        reasoning=request.reasoning,
    )
    if payload.get("status") == "queued":
        background_tasks.add_task(import_service.run_import_job, payload["import_id"])
    return payload


@app.delete("/api/documents/{document_id}")
def remove_document(document_id: int):
    return import_service.delete_document(document_id)


# ---------------------------------------------------------------- 图谱查询与讲解

@app.get("/api/graph")
def read_graph(map_id: int | None = None):
    if map_id is not None:
        return graph_service.get_graph(map_id)
    with get_db() as conn:
        row = conn.execute("SELECT id FROM maps WHERE deleted_at IS NULL ORDER BY id LIMIT 1").fetchone()
    if row is None:
        return {"map_id": None, "nodes": [], "edges": [], "groups": [], "refs": []}
    return graph_service.get_graph(int(row["id"]))


@app.get("/api/concepts/{concept_id}")
def read_concept(concept_id: int):
    return graph_service.get_concept(concept_id)


@app.get("/api/relations/{relation_id}")
def read_relation(relation_id: int):
    return graph_service.get_relation(relation_id)


@app.post("/api/relations/{relation_id}/thought-chain")
def read_thought_chain(relation_id: int, request: GenerateRequest | None = None):
    force = bool(request.force) if request else False
    return chain_service.get_thought_chain(relation_id, force=force)


@app.post("/api/relations/{relation_id}/causal-analysis")
def read_causal_analysis(relation_id: int, request: GenerateRequest | None = None):
    force = bool(request.force) if request else False
    return chain_service.get_causal_analysis(relation_id, force=force)


def _sse_response(events) -> StreamingResponse:
    """把事件生成器包成 SSE（每个事件一行 data: JSON）。生成过程中的业务/模型错误也以 error 事件发给前端。"""
    def gen():
        try:
            for event in events:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except (UltimindError, llm.LLMError) as exc:
            yield f"data: {json.dumps({'type': 'error', 'message': str(exc)}, ensure_ascii=False)}\n\n"
        except Exception as exc:  # noqa: BLE001 - 流已开始，只能以事件形式报告
            logger.exception("流式生成失败")
            yield f"data: {json.dumps({'type': 'error', 'message': f'生成失败：{exc}'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/relations/{relation_id}/thought-chain/stream")
def stream_thought_chain(relation_id: int, request: GenerateRequest | None = None):
    force = bool(request.force) if request else False
    return _sse_response(chain_service.stream_thought_chain(relation_id, force=force))


@app.post("/api/relations/{relation_id}/causal-analysis/stream")
def stream_causal_analysis(relation_id: int, request: GenerateRequest | None = None):
    force = bool(request.force) if request else False
    return _sse_response(chain_service.stream_causal_analysis(relation_id, force=force))


# ---------------------------------------------------------------- 编辑：概念

@app.post("/api/maps/{map_id}/concepts")
def post_concept(map_id: int, request: ConceptCreate):
    return graph_service.create_concept(
        map_id, name=request.name, definition=request.definition, context=request.context,
        group_id=request.group_id, x=request.x, y=request.y, entity_id=request.entity_id,
        alias=request.alias, node_kind=request.node_kind, mastery=request.mastery,
    )


@app.patch("/api/maps/{map_id}/concepts/{concept_id}")
def patch_concept(map_id: int, concept_id: int, request: ConceptPatch):
    return graph_service.update_concept(map_id, concept_id, request.model_dump(exclude_unset=True))


@app.get("/api/maps/{map_id}/concepts/{concept_id}/delete-preview")
def preview_delete_concept(map_id: int, concept_id: int):
    return graph_service.delete_concept_preview(map_id, concept_id)


@app.delete("/api/maps/{map_id}/concepts/{concept_id}")
def remove_concept(map_id: int, concept_id: int, confirm: bool = False, delete_entity: bool = False):
    if not confirm:
        raise BadInput("删除概念前请先查看影响范围并确认（需要 confirm=true）")
    return graph_service.delete_concept(map_id, concept_id, delete_entity=delete_entity)


# ---------------------------------------------------------------- 概念本体（概念 ID）管理

@app.get("/api/maps/{map_id}/entities")
def read_entities(map_id: int, q: str = ""):
    return {"map_id": map_id, "entities": graph_service.list_entities(map_id, q)}


@app.get("/api/maps/{map_id}/entities/{entity_id}")
def read_entity(map_id: int, entity_id: int):
    return graph_service.get_entity(map_id, entity_id)


@app.get("/api/maps/{map_id}/entities/{entity_id}/delete-preview")
def preview_delete_entity(map_id: int, entity_id: int):
    return graph_service.delete_entity_preview(map_id, entity_id)


@app.delete("/api/maps/{map_id}/entities/{entity_id}")
def remove_entity(map_id: int, entity_id: int, confirm: bool = False):
    if not confirm:
        raise BadInput("删除概念本体前请先查看影响范围并确认（需要 confirm=true）")
    return graph_service.delete_entity(map_id, entity_id)


@app.post("/api/maps/{map_id}/entity-merge-preview")
def preview_entity_merge(map_id: int, request: EntityMergeRequest):
    return graph_service.merge_entities_preview(
        map_id, request.source_id, request.target_id, collapse_same_group=request.collapse_same_group
    )


@app.post("/api/maps/{map_id}/entity-merge")
def apply_entity_merge(map_id: int, request: EntityMergeRequest):
    return graph_service.merge_entities(
        map_id, request.source_id, request.target_id, collapse_same_group=request.collapse_same_group
    )


@app.post("/api/maps/{map_id}/entity-split-preview")
def preview_entity_split(map_id: int, request: EntitySplitRequest):
    return graph_service.split_entity_preview(map_id, request.entity_id, request.occurrence_ids, name=request.name)


@app.post("/api/maps/{map_id}/entity-split")
def apply_entity_split(map_id: int, request: EntitySplitRequest):
    return graph_service.split_entity(map_id, request.entity_id, request.occurrence_ids, name=request.name)


# ---------------------------------------------------------------- 编辑：关系

@app.post("/api/maps/{map_id}/relations")
def post_relation(map_id: int, request: RelationCreate):
    return graph_service.create_relation(
        map_id, source_id=request.source_id, target_id=request.target_id,
        type=request.type, explanation=request.explanation,
    )


@app.patch("/api/maps/{map_id}/relations/{relation_id}")
def patch_relation(map_id: int, relation_id: int, request: RelationPatch):
    return graph_service.update_relation(map_id, relation_id, request.model_dump(exclude_unset=True))


@app.get("/api/maps/{map_id}/relations/{relation_id}/delete-preview")
def preview_delete_relation(map_id: int, relation_id: int):
    return graph_service.delete_relation_preview(map_id, relation_id)


@app.delete("/api/maps/{map_id}/relations/{relation_id}")
def remove_relation(map_id: int, relation_id: int, confirm: bool = False):
    if not confirm:
        raise BadInput("删除关系前请先查看影响范围并确认（需要 confirm=true）")
    return graph_service.delete_relation(map_id, relation_id)


# ---------------------------------------------------------------- 编辑：分组 / 引用

@app.post("/api/maps/{map_id}/groups")
def post_group(map_id: int, request: GroupCreate):
    return graph_service.create_group(map_id, name=request.name, hub_id=request.hub_id)


@app.post("/api/maps/{map_id}/groups/materialize")
def materialize_groups(map_id: int, request: MaterializeRequest):
    return graph_service.materialize_groups(map_id, request.groups)


@app.patch("/api/maps/{map_id}/groups/{group_id}")
def patch_group(map_id: int, group_id: int, request: GroupPatch):
    return graph_service.update_group(map_id, group_id, request.model_dump(exclude_unset=True))


@app.get("/api/maps/{map_id}/groups/{group_id}/delete-preview")
def preview_delete_group(map_id: int, group_id: int):
    return graph_service.delete_group_preview(map_id, group_id)


@app.delete("/api/maps/{map_id}/groups/{group_id}")
def remove_group(map_id: int, group_id: int, confirm: bool = False):
    if not confirm:
        raise BadInput("删除分组前请先查看影响范围并确认（需要 confirm=true）")
    return graph_service.delete_group(map_id, group_id)


# ---------------------------------------------------------------- 文档贡献移除

@app.get("/api/maps/{map_id}/documents/{document_id}/removal-preview")
def preview_doc_removal(map_id: int, document_id: int):
    return graph_service.doc_removal_preview(map_id, document_id)


@app.post("/api/maps/{map_id}/documents/{document_id}/remove")
def remove_doc_contribution(map_id: int, document_id: int, confirm: bool = False, request: RemoveRequest | None = None):
    confirmed = confirm or bool(request and request.confirm)
    if not confirmed:
        raise BadInput("移除资料贡献前请先查看预览并确认（需要 confirm=true）")
    return graph_service.remove_document_contribution(map_id, document_id)


# ---------------------------------------------------------------- 合并脑图

@app.post("/api/maps/{map_id}/merge-preview")
def preview_merge(map_id: int, request: MergePreviewRequest):
    return merge_service.merge_preview(map_id, request.source_ids, use_ai=request.use_ai)


@app.post("/api/maps/{map_id}/merge")
def apply_merge(map_id: int, request: MergeApplyRequest):
    return merge_service.apply_merge(map_id, request.preview_id, request.selected_keys)


# ---------------------------------------------------------------- 历史版本（检查点）

@app.get("/api/maps/{map_id}/versions")
def read_versions(map_id: int):
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在或已被删除")
        versions = map_store.list_versions(conn, map_id)
    return {"map_id": map_id, "versions": versions}


@app.post("/api/maps/{map_id}/versions")
def create_version_route(map_id: int, request: VersionCreateRequest | None = None):
    label = (request.label if request else "").strip() or "手动保存"
    with get_db() as conn:
        row = conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone()
        if row is None:
            raise NotFound("脑图不存在或已被删除")
        ver = map_store.create_version(conn, map_id, label, "manual", auto=False)
        versions = map_store.list_versions(conn, map_id)
    return {**ver, "versions": versions}


@app.delete("/api/maps/{map_id}/versions/{version_id}")
def delete_version_route(map_id: int, version_id: int):
    return map_store.delete_version(map_id, version_id)


@app.post("/api/maps/{map_id}/versions/{version_id}/restore")
def restore_version_route(map_id: int, version_id: int, request: RemoveRequest | None = None):
    confirmed = bool(request and request.confirm)
    if not confirmed:
        raise BadInput("恢复历史版本前请确认（需要 confirm=true）")
    return map_store.restore_version(map_id, version_id)


# ---------------------------------------------------------------- 解题思路 / 全局解题记录 / 能力探测

def _validate_reasoning(level) -> str | None:
    if level in (None, ""):
        return None
    lv = str(level).strip().lower()
    if lv not in REASONING_LEVELS:
        raise BadInput(f"思考强度只能是：{'、'.join(REASONING_LEVELS)}")
    return lv


@app.get("/api/models")
def read_models():
    return capability_service.list_models()


@app.get("/api/capabilities")
def read_capabilities(model: str = ""):
    return capability_service.get_capabilities(model or None)


@app.post("/api/capabilities")
def post_capabilities(request: CapabilityRequest | None = None):
    req = request or CapabilityRequest()
    return capability_service.probe(req.model, req.levels)


@app.post("/api/capabilities/probe")
def probe_capabilities(request: CapabilityRequest | None = None):
    req = request or CapabilityRequest()
    return capability_service.probe(req.model, req.levels)


@app.post("/api/capabilities/unlock")
def unlock_capabilities(request: CapabilityRequest | None = None):
    req = request or CapabilityRequest()
    return capability_service.unlock(req.model, req.level)


# ---------------------------------------------------------------- AI 编辑（提问 + 改图）

class AiChatRequest(BaseModel):
    message: str
    mode: str | None = None
    chat_id: int | None = None
    reasoning: str | None = None
    preview: bool = False
    base_seq: int | None = None
    request_id: str = ""
    focus_concept_id: int | None = None


class AiChatCreate(BaseModel):
    title: str = ""


class AiUndoRequest(BaseModel):
    edit_id: int | None = None


@app.post("/api/maps/{map_id}/ai/chat")
def ai_chat(map_id: int, request: AiChatRequest):
    reasoning = _validate_reasoning(request.reasoning)
    return ai_edit_service.chat(
        map_id, request.message, mode=request.mode, chat_id=request.chat_id, reasoning=reasoning,
        preview=request.preview, base_seq=request.base_seq, request_id=request.request_id,
        focus_concept_id=request.focus_concept_id,
    )


@app.post("/api/maps/{map_id}/ai/chat/stream")
def ai_chat_stream(map_id: int, request: AiChatRequest):
    reasoning = _validate_reasoning(request.reasoning)
    text = str(request.message or "").strip()
    if not text:
        raise BadInput("消息不能为空")
    if len(text) > 4000:
        raise BadInput("消息过长（最多 4000 字）")
    with get_db() as conn:
        if conn.execute("SELECT 1 FROM maps WHERE id = ? AND deleted_at IS NULL", (map_id,)).fetchone() is None:
            raise NotFound("脑图不存在")
    events = ai_edit_service.chat_stream_events(
        map_id, text, mode=request.mode, chat_id=request.chat_id, reasoning=reasoning,
        preview=request.preview, base_seq=request.base_seq, request_id=request.request_id,
        focus_concept_id=request.focus_concept_id,
    )

    def flat():
        for ev in events:
            payload = {"type": ev["event"]}
            payload.update(ev.get("data") or {})
            yield payload

    return _sse_response(flat())


@app.get("/api/maps/{map_id}/ai/chats")
def ai_list_chats(map_id: int):
    return ai_edit_service.list_chats(map_id)


@app.post("/api/maps/{map_id}/ai/chats")
def ai_create_chat(map_id: int, request: AiChatCreate | None = None):
    req = request or AiChatCreate()
    return ai_edit_service.create_chat(map_id, req.title)


@app.get("/api/maps/{map_id}/ai/chats/{chat_id}")
def ai_get_chat(map_id: int, chat_id: int):
    return ai_edit_service.get_chat(map_id, chat_id)


@app.delete("/api/maps/{map_id}/ai/chats/{chat_id}")
def ai_delete_chat(map_id: int, chat_id: int):
    return ai_edit_service.delete_chat(map_id, chat_id)


@app.post("/api/maps/{map_id}/ai/undo")
def ai_undo(map_id: int, request: AiUndoRequest | None = None):
    req = request or AiUndoRequest()
    return ai_edit_service.undo_ai_edit(map_id, req.edit_id)


# ---------------------------------------------------------------- 局部重生成（变更预览 → 应用）

@app.post("/api/maps/{map_id}/local-regen")
def create_local_regen(map_id: int, request: LocalRegenRequest):
    return local_regen_service.create_proposal(map_id, request.kind, request.target, request.instruction)


@app.get("/api/local-regens/{regen_id}")
def read_local_regen(regen_id: int):
    return local_regen_service.get_regen(regen_id)


@app.delete("/api/local-regens/{regen_id}")
def discard_local_regen(regen_id: int):
    return local_regen_service.discard_regen(regen_id)


@app.post("/api/local-regens/{regen_id}/apply")
def apply_local_regen(regen_id: int):
    return local_regen_service.apply_regen(regen_id)


# ---------------------------------------------------------------- 静态前端

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})
