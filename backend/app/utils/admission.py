"""
重任务内存准入控制 (admission control, #42)。

思路: 每个重任务按"估算峰值内存"从**动态预算**(宿主 MemAvailable + 在跑重任务实占 − 余量)里**预约**一份额度;
- 预约成功 → 入队执行, 结束时释放;
- 预约不下(预算满) → 提交时回 503「服务器资源紧张, 请稍后重试」(而不是硬塞导致宿主 OOM);
- 估算 > 单 worker 封顶 → 回 400「数据过大, 超单任务内存上限」(再多并发也跑不动, 早拒早好)。

估算权重按 3.6MB / 80MB 两点实测标定的线性模型 weight = (base + slope×上传数据MB) × 安全系数。
真实峰值(GB)实测:
  step       3.6MB   80MB
  qc          1.5     2.8
  normalize   2.1    30.7   ← SCT 大数据内存大户
  reduce      1.5     7.5
  cluster     1.6     8.2
  annotate    3.3     9.4
  markers     2.0    11.6
  enrich      3.7     3.8
  monocle     5.0   >63(OOM)  ← 大数据最凶
  cellchat    1.8     7.3
  wgcna       3.2    10.0
  infercnv   11.0     (标定中, 暂用保守值)
"""
import asyncio
import glob
import json
import logging
import os
import tempfile

logger = logging.getLogger(__name__)

# 串行化"算预算 + 原子预约": 后端单进程单事件循环, 这把锁消除 dynamic_budget 快照与 Lua eval
# 之间的 TOCTOU(多协程同时看到够用各自预约 → 超订)。每次预约只是几次 Redis 往返, 锁持有极短。(bot #64)
_reserve_lock = asyncio.Lock()

RESV_HASH = "scc:mem_resv"          # Redis hash: task_id -> 预约峰值 GB
ALIVE_FMT = "scc:resv_alive:{tid}"  # TTL 存活键; reaper 据此回收泄漏的预约
WMEM_PREFIX = "scc:wmem:"           # worker 上报: scc:wmem:<task_id> = 任务容器实时 memory.current(bytes), 短 TTL 自清


def host_mem_available_gb() -> float:
    """宿主真实可用内存(GB)。backend 容器无 LXCFS, /proc/meminfo 即宿主内存, 反映含别人非-Docker 进程的真实空闲。"""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024 / 1024  # KB → GB
    except Exception:
        pass
    return 256.0  # 读不到 → 保守退化值


async def heavy_actual_gb(r) -> float:
    """在跑重任务的实际内存占用之和(GB)。worker 在监督循环里把各自 memory.current 写到 scc:wmem:*。"""
    try:
        keys = await r.keys(WMEM_PREFIX + "*")
        if not keys:
            return 0.0
        vals = await r.mget(keys)
        total = 0.0
        for v in vals:
            if not v:
                continue
            try:
                total += float(v.decode() if isinstance(v, (bytes, bytearray)) else v)
            except (ValueError, AttributeError):
                pass
        return total / 1024 / 1024 / 1024  # bytes → GB
    except Exception:
        return 0.0


async def dynamic_budget_gb(r, settings) -> float:
    """动态总预算 = MemAvailable + 在跑重任务实占 − 安全余量。
    加回"实占"是为了不和 MemAvailable 双重扣减(MemAvailable 已减过这些任务的当前占用, 而预约扣的是它们的峰值)。
    净效果: 约束变成 sum(预约峰值) ≤ 宿主总内存 − 非重任务占用 − 余量, 既实时又防超订。"""
    avail = host_mem_available_gb()
    actual = await heavy_actual_gb(r)
    return max(0.0, avail + actual - float(settings.heavy_mem_reserve_gb))

# (base_gb, slope_gb_per_MB) — 过两实测点的直线
_W = {
    "qc":        (1.44, 0.017),
    "normalize": (0.76, 0.374),
    "reduce":    (1.23, 0.079),
    "cluster":   (1.33, 0.086),
    "annotate":  (3.02, 0.080),
    "markers":   (1.50, 0.126),
    "enrich":    (3.66, 0.002),
    "monocle":   (2.20, 0.900),   # OOM 截尾, slope 取保守
    "cellchat":  (1.52, 0.073),
    "wgcna":     (2.85, 0.089),
    "infercnv":  (7.00, 1.000),   # 标定中, 取陡保守值
    "scenic":    (3.00, 0.300),   # GENIE3 随机森林 + AUCell, 随基因/细胞数上升
    # 其余轻量子步骤
    "markers_pairwise": (1.5, 0.13),
    "subset_cluster":   (1.3, 0.09),
    "merge_celltypes":  (1.3, 0.05),
    "marker_expr":      (1.0, 0.02),
    "convert":          (1.0, 0.05),
}
_DEFAULT = (4.0, 0.4)
_SAFETY = 1.25

# 首选: 以细胞数为规模代理(比压缩文件 MB 稳——压缩比差异大, 真正决定内存的是细胞数)。
# slope = 每千细胞 GB, 由 ~45451 细胞示例集逐步实测峰值 / 45.451 标定;
# inferCNV 由 1888 细胞 11GB 这个点取陡值(它随细胞数涨得最快、最易 OOM)。
_WC_BASE = 0.5  # 固定开销(R+Seurat 加载等)
_WC = {
    "qc":        0.06,
    "normalize": 0.68,
    "reduce":    0.17,
    "cluster":   0.18,
    "annotate":  0.21,
    "markers":   0.26,
    "enrich":    0.08,
    "monocle":   1.40,
    "cellchat":  0.16,
    "wgcna":     0.22,
    "infercnv":  5.80,
    "scenic":    0.30,
    "markers_pairwise": 0.26,
    "subset_cluster":   0.18,
    "merge_celltypes":  0.10,
    "marker_expr":      0.05,
}
_WC_DEFAULT = 0.5


_INPUT_EXTENSIONS = {".rds", ".h5ad", ".h5seurat", ".h5", ".rdata", ".loom", ".csv", ".tsv", ".txt"}


def input_paths_from_params(params: dict) -> list[str] | None:
    """None 表示沿用已完成步骤，显式文件选择则只评估本次输入。"""
    paths = params.get("rds_file_paths")
    if paths is not None:
        if not isinstance(paths, list) or not paths:
            raise ValueError("请选择有效的数据文件")
        return paths
    path = params.get("rds_file_path")
    return [path] if path is not None else None


def validate_input_paths(project_path: str, paths: list[str]) -> None:
    from app.utils.storage_paths import is_path_within
    if not paths or any(not isinstance(p, str) or not p or
                        not is_path_within(p, project_path) or not os.path.isfile(p) or
                        os.path.splitext(p)[1].lower() not in _INPUT_EXTENSIONS for p in paths):
        raise ValueError("所选数据文件不存在或不属于当前项目，请重新选择")


def _input_files(project_path: str) -> list[str]:
    return [p for p in glob.glob(os.path.join(project_path, "_uploaded", "*"))
            if os.path.isfile(p) and os.path.splitext(p)[1].lower() in _INPUT_EXTENSIONS]


def _input_mb(project_path: str, input_paths: list[str] | None = None) -> float:
    """显式输入按本次文件求和，旧任务保持项目目录回退。"""
    if input_paths is not None:
        return sum(os.path.getsize(p) for p in input_paths) / 1e6
    try:
        cands = _input_files(project_path) or glob.glob(os.path.join(project_path, "*.rds"))
        return max(os.path.getsize(f) for f in cands) / 1e6 if cands else 50.0
    except OSError:
        return 50.0


def _input_signature(path: str) -> dict:
    st = os.stat(path)
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def cache_input_cell_count(path: str, n_cells: int, signature: dict | None = None) -> None:
    """解析成功的计数绑定到具体文件版本，缓存写入失败不影响解析结果。"""
    temporary = None
    try:
        current = _input_signature(path)
        if n_cells <= 0 or (signature is not None and signature != current):
            return
        with tempfile.NamedTemporaryFile(mode="w", prefix=".scc-count-", suffix=".json",
                                         dir=os.path.dirname(path), delete=False) as f:
            temporary = f.name
            json.dump({**current, "n_obs": n_cells}, f)
        os.replace(temporary, path + ".scc_cell_count.json")
    except OSError:
        logger.warning("无法缓存输入文件细胞数 %s", path, exc_info=True)
    finally:
        if temporary and os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                logger.warning("无法清理细胞数缓存临时文件 %s", temporary, exc_info=True)


def _n_cells(project_path: str) -> int | None:
    """从已完成步骤的结果 json 读细胞数(stats.cells / qc 的 total_cells_after; jsonlite 会包成单元素数组)。
    用于单步重跑/已跑过的项目; 全流程首次提交无结果 json, 由调用方传 n_cells。拿不到返回 None。"""
    def _u(v):
        return v[0] if isinstance(v, list) and v else v
    try:
        # 确定性顺序: 优先 qc(total_cells_after 是规范的过滤后细胞数), 其余按名排序, 避免 glob 顺序不定致估算飘
        qc = os.path.join(project_path, "qc_result.json")
        files = ([qc] if os.path.exists(qc) else []) + sorted(
            f for f in glob.glob(os.path.join(project_path, "*_result.json"))
            if os.path.basename(f) != "qc_result.json")
        for f in files:
            try:
                with open(f) as fh:
                    st = (json.load(fh) or {}).get("stats", {}) or {}
                c = _u(st.get("cells")) or _u(st.get("total_cells_after"))
                if c and int(c) > 0:
                    return int(c)
            except Exception:
                continue
    except Exception:
        pass
    return None



def _n_cells_from_input(project_path: str, input_paths: list[str] | None = None) -> int | None:
    """只使用文件版本匹配的解析计数；忽略旧的项目级无来源缓存。"""
    paths = _input_files(project_path) if input_paths is None else input_paths
    if not paths:
        return None
    total = 0
    for path in paths:
        signature = _input_signature(path)
        n = None
        try:
            with open(path + ".scc_cell_count.json") as f:
                data = json.load(f)
            if isinstance(data, dict) and all(data.get(k) == v for k, v in signature.items()):
                n = _safe_int(data.get("n_obs"))
        except (OSError, ValueError, TypeError):
            pass
        if not n and path.lower().endswith(".h5ad"):
            try:
                import anndata
                data = anndata.read_h5ad(path, backed="r")
                try:
                    n = int(data.n_obs)
                finally:
                    data.file.close()
                cache_input_cell_count(path, n, signature)
            except Exception:
                logger.debug("无法读取 H5AD 细胞数 %s", path, exc_info=True)
        if not n:
            return None
        total += n
    return total


def _safe_int(v) -> int | None:
    """容错把 JSON 来的数字(可能 float/str/None)转正整数, 否则 None。"""
    try:
        return int(v) if v is not None and float(v) > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def estimate_weight_gb(step: str, project_path: str | None, n_cells: int | None = None,
                       input_paths: list[str] | None = None) -> float:
    """估算某步骤峰值内存(GB)。
    - 显式选择了输入文件 → 忽略历史结果及其他上传文件，只读取这些文件的版本化计数;
    - 未选择新输入时，服务端从结果 json 读到的细胞数可信 → 直接用细胞公式;
    - 全流程首次提交若能从上传 h5ad 解析出 n_obs → 也直接用细胞公式;
    - 只有客户端传入的 n_cells(不可信) → 取'细胞估算'与'文件MB估算'的较大者,
      防客户端报小绕过 400(文件MB由上传文件实测、客户端改不了);
    - 都拿不到细胞数 → 退回纯文件 MB 旧公式。"""
    def _cell_w(cells: int) -> float:
        per1k = _WC.get(step, _WC_DEFAULT)
        return (_WC_BASE + per1k * cells / 1000.0) * _SAFETY

    if input_paths is not None:
        validate_input_paths(project_path, input_paths)
        server_cells = _n_cells_from_input(project_path, input_paths)
    else:
        server_cells = (_n_cells(project_path) or _n_cells_from_input(project_path)) if project_path else None
    client_cells = _safe_int(n_cells)

    if server_cells and server_cells > 0:
        # 新输入的服务端解析结果是当前文件的真值，旧页面的计数不能覆盖它。
        cells = server_cells if input_paths is not None else max(server_cells, client_cells or 0)
        return round(max(2.0, _cell_w(cells)), 1)

    base, slope = _W.get(step, _DEFAULT)
    mb = (_input_mb(project_path, input_paths) if input_paths is not None else _input_mb(project_path)) if project_path else 50.0
    w_file = (base + slope * mb) * _SAFETY
    if client_cells:
        return round(max(2.0, _cell_w(client_cells), w_file), 1)
    return round(max(2.0, w_file), 1)


# 原子预约: 累加 hash 现有预约, 容得下才 HSET 并返回 1
_RESERVE_LUA = """
local sum = 0
for _, v in ipairs(redis.call('HVALS', KEYS[1])) do sum = sum + tonumber(v) end
local w = tonumber(ARGV[1]); local budget = tonumber(ARGV[2])
if sum + w <= budget then
  redis.call('HSET', KEYS[1], ARGV[3], w)
  return 1
else
  return 0
end
"""


async def try_reserve(r, task_id: str, weight: float, settings, ttl: int) -> bool:
    """原子地从**动态预算**预约 weight(峰值估算)。成功返回 True 并落 TTL 存活键(防泄漏)。"""
    async with _reserve_lock:  # 算预算+eval 整体串行, 防快照 TOCTOU 超订
        budget = await dynamic_budget_gb(r, settings)
        ok = await r.eval(_RESERVE_LUA, 1, RESV_HASH, str(weight), str(budget), str(task_id))
    if ok:
        try:
            await r.set(ALIVE_FMT.format(tid=task_id), "1", ex=ttl)
        except Exception:
            pass
    return bool(ok)


async def release(r, task_id: str) -> None:
    try:
        await r.hdel(RESV_HASH, str(task_id))
        await r.delete(ALIVE_FMT.format(tid=task_id))
    except Exception:
        pass


async def current_reserved_gb(r) -> float:
    try:
        vals = await r.hvals(RESV_HASH)
        return sum(float(v) for v in vals)
    except Exception:
        return 0.0


async def precheck(step: str, project_path: str | None, settings,
                   input_paths: list[str] | None = None) -> tuple[bool, int, str]:
    """提交时建议性预检(不预约, 仅快速失败给前端弹窗)。返回 (ok, http_code, msg)。"""
    if step in ("plot_markers", "cellchat_pathway", "scenic_regulon"):  # quick 步骤不走预算
        return True, 0, ""
    weight = estimate_weight_gb(step, project_path, input_paths=input_paths)
    if weight > settings.worker_mem_cap_gb:
        return False, 400, (f"数据过大：该步骤预计需 ~{weight:.0f}GB, 超过单任务内存上限 "
                            f"{settings.worker_mem_cap_gb}GB。请拆分数据或联系管理员调大上限。")
    try:
        import redis.asyncio as aioredis
        r = aioredis.from_url(settings.redis_url, socket_timeout=None)
        try:
            used = await current_reserved_gb(r)
            budget = await dynamic_budget_gb(r, settings)
        finally:
            try:
                await r.aclose()
            except Exception:
                pass
        if used + weight > budget:
            return False, 503, "服务器资源紧张, 请稍后重试(当前可用内存不足以再起这个任务)。"
    except Exception as e:
        logger.warning(f"[admission] precheck redis 异常, 放行: {e}")
    return True, 0, ""


async def reap_stale(r) -> int:
    """回收存活键已过期(后端崩溃泄漏)的预约。供后台 reaper 定期调用。"""
    n = 0
    try:
        fields = await r.hkeys(RESV_HASH)
        for f in fields:
            tid = f.decode() if isinstance(f, (bytes, bytearray)) else f
            alive = await r.exists(ALIVE_FMT.format(tid=tid))
            if not alive:
                await r.hdel(RESV_HASH, tid)
                n += 1
    except Exception:
        pass
    return n
