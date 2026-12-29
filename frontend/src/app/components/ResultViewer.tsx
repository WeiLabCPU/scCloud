/**
 * scCloud v2 — 分析结果可视化组件
 * 实时从后端 API (/api/tasks/{id}/result) 获取真实数据并渲染。
 * 各步骤均使用 R 引擎运算后返回的结构化 JSON，不再依赖 Demo 数据。
 *
 * 懒加载策略：
 *  - qc       → QCResultTabs 自管理（文字统计，无大图）
 *  - normalize → 自动加载（只有统计数字，无大图表，无需按钮）
 *  - 其他     → 用户点击"加载可视化结果"后再 fetch（防止大数据崩溃）
 */
"use client";

import React, { Component, type ComponentType, type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { type Task, submitTask, getTask, apiFetch, authedFetch, getAuthToken} from "../lib/api";
import ProgressTracker from "./ProgressTracker";

import QCResultTabs from "./QCResultTabs";
import MultiSelectDropdown from "./MultiSelectDropdown";
import GeneAutocomplete from "./GeneAutocomplete";
import AnnotateResult from "./AnnotateResult";
import ImageLightbox from "./ImageLightbox";
import {
  DeckScatterPlot,
  EnrichBubble,
  type ScatterData,
  type EnrichData,
  VolcanoPlot,
  type VolcanoPoint,
} from "./charts";

/* ===== Error Boundary — 防止图表报错崩溃整页 ===== */

interface EBState { hasError: boolean; message: string }
class ResultErrorBoundary extends Component<{ children: ReactNode }, EBState> {
  constructor(props: { children: ReactNode }) {
    super(props);
    this.state = { hasError: false, message: "" };
  }
  static getDerivedStateFromError(err: Error) {
    return { hasError: true, message: err?.message ?? "未知错误" };
  }
  componentDidCatch() { /* 可接入 Sentry */ }
  render() {
    if (this.state.hasError) {
      return (
        <div className="callout callout-danger text-xs p-4 space-y-1">
          <p className="font-semibold">⚠ 可视化渲染出错</p>
          <p style={{ fontFamily: "var(--font-mono)", wordBreak: "break-all" }}>{this.state.message}</p>
          <button
            className="mt-2 px-3 py-1 text-xs rounded text-white"
            style={{ background: "var(--clr-amber)" }}
            onClick={() => this.setState({ hasError: false, message: "" })}
          >重新加载</button>
        </div>
      );
    }
    return this.props.children;
  }
}

/** 安全提取散点数据（兼容 R 返回的大小写 x/X，以及 jsonlite 数组格式） */
function safeScatter(raw: unknown): ScatterData | undefined {
  if (!raw || typeof raw !== "object") return undefined;
  const r = raw as Record<string, unknown>;
  const x = (r.x ?? r.X) as number[] | undefined;
  const y = (r.y ?? r.Y) as number[] | undefined;
  const cluster = safeLabels(r.cluster ?? r.Cluster ?? r.label);
  if (!Array.isArray(x) || !Array.isArray(y)) return undefined;
  const result: ScatterData = { x, y, cluster: cluster ?? x.map(() => "0") };
  const celltype = safeLabels(r.celltype);
  const sample = safeLabels(r.sample);
  const group = safeLabels(r.group);
  if (celltype) result.celltype = celltype;
  if (sample) result.sample = sample;
  if (group) result.group = group;
  return result;
}

/**
 * 安全提取字符串字段 —— R jsonlite 可能把单元素向量序列化为 ["path"] 数组。
 * 统一取第一个元素或直接返回字符串。
 */
function safeString(val: unknown): string | undefined {
  if (typeof val === "string") return val;
  if (Array.isArray(val) && typeof val[0] === "string") return val[0] as string;
  return undefined;
}

/** 分类标签统一转字符串；R 结果里的 null/NA 统一成 "NA"，避免图表排序时对 null 调 replace。 */
function safeLabels(val: unknown): string[] | undefined {
  if (!Array.isArray(val)) return undefined;
  return val.map((v) => (v === null || v === undefined ? "NA" : String(v)));
}

/** 后端会把单元素数组压成标量；可视化字段统一还原成数组，避免对字符串调用 .map()。 */
function asArray<T = unknown>(val: unknown): T[] {
  if (Array.isArray(val)) return val as T[];
  if (val === null || val === undefined || val === "") return [];
  return [val as T];
}

function safeNumber(val: unknown): number | undefined {
  const raw = Array.isArray(val) ? val[0] : val;
  if (typeof raw === "number" && Number.isFinite(raw)) return raw;
  if (typeof raw === "string" && raw.trim() !== "") {
    const n = Number(raw);
    if (Number.isFinite(n)) return n;
  }
  return undefined;
}

/** RFC 4180 CSV 单元格转义 */
function escapeCsvCell(val: unknown): string {
  if (val === null || val === undefined) return "";
  const s = String(val);
  if (/[",\r\n]/.test(s)) {
    return `"${s.replace(/"/g, '""')}"`;
  }
  return s;
}

/** 随机降采样散点数据到 maxN 个点，防止大数据集导致渲染崩溃 */
function downsampleScatter(data: ScatterData, maxN = 3000): ScatterData {
  if (data.x.length <= maxN) return data;
  const step = Math.ceil(data.x.length / maxN);
  const x: number[] = [];
  const y: number[] = [];
  const cluster: string[] = [];
  const celltype: string[] = [];
  const sample: string[] = [];
  const group: string[] = [];
  for (let i = 0; i < data.x.length; i += step) {
    x.push(data.x[i]);
    y.push(data.y[i]);
    cluster.push(data.cluster[i]);
    if (data.celltype) celltype.push(data.celltype[i]);
    if (data.sample) sample.push(data.sample[i]);
    if (data.group) group.push(data.group[i]);
  }
  const result: ScatterData = { x, y, cluster };
  if (data.celltype) result.celltype = celltype;
  if (data.sample) result.sample = sample;
  if (data.group) result.group = group;
  return result;
}

/**
 * 带 Bearer token 认证的图片组件。
 * 浏览器 <img> 标签无法传 Authorization header，
 * 改用 fetch 拉取 blob 后转为对象 URL 注入 <img>。
 */
function AuthImg({ src, alt, className, style }: {
  src: string | null;
  alt: string;
  className?: string;
  style?: React.CSSProperties;
}) {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [failed, setFailed]   = useState(false);
  const [isPdf, setIsPdf] = useState(false);
  const [lightboxOpen, setLightboxOpen] = useState(false);

  useEffect(() => {
    if (!src) return;
    const controller = new AbortController();
    let objectUrl = "";
    setFailed(false);
    setBlobUrl(null);
    setLightboxOpen(false);
    authedFetch(src, { signal: controller.signal })
      .then((r) => {
        if (!r.ok) throw new Error(`${r.status}`);
        const ct = r.headers.get("content-type") || "";
        return r.blob().then((blob) => ({ blob, isPdf: ct.includes("pdf") }));
      })
      .then(({ blob, isPdf: pdf }) => {
        const url = URL.createObjectURL(blob);
        if (controller.signal.aborted) {
          URL.revokeObjectURL(url);
          return;
        }
        objectUrl = url;
        setBlobUrl(url);
        setIsPdf(pdf);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [src]);

  if (!src || failed) return <div className="callout text-xs py-6 text-center" style={{ color: "var(--clr-text-faint)" }}>图片暂不可用（请重新运行该步骤）</div>;
  if (!blobUrl) return <div className="flex justify-center py-8"><div className="w-5 h-5 border-2 rounded-full border-t-transparent animate-spin" style={{ borderColor: "var(--clr-amber)", borderTopColor: "transparent" }} /></div>;
  if (isPdf) {
    return <embed src={blobUrl} type="application/pdf" className={className} style={{ ...style, width: "100%", minHeight: 600 }} />;
  }
  return (
    <>
      {/* eslint-disable-next-line @next/next/no-img-element */}
      <img
        src={blobUrl}
        alt={alt}
        className={className}
        style={{ cursor: "zoom-in", ...style }}
        title="点击放大查看（滚轮缩放 / 拖拽平移）"
        onClick={() => setLightboxOpen(true)}
      />
      <ImageLightbox
        src={blobUrl}
        alt={alt}
        open={lightboxOpen}
        onClose={() => setLightboxOpen(false)}
      />
    </>
  );
}

/** 
 * 带 Bearer token 的文件下载按钮组件。
 */
function AuthDownloadLink({ url, filename, className, style, title, children }: { url: string, filename: string, className?: string, style?: React.CSSProperties, title?: string, children: React.ReactNode }) {
  const [downloading, setDownloading] = useState(false);
  const [dlError, setDlError] = useState<string | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  const handleDownload = async (e: React.MouseEvent) => {
    e.preventDefault();
    if (downloading) return;
    setDownloading(true);
    setDlError(null);
    if (timerRef.current) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    try {
      const res = await authedFetch(url);
      if (!res.ok) throw new Error("下载失败");
      const blob = await res.blob();
      const blobUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = blobUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(blobUrl);
    } catch {
      setDlError("文件获取失败，可能是不存在或已经过期");
      timerRef.current = setTimeout(() => setDlError(null), 4000);
    } finally {
      setDownloading(false);
    }
  };

  return (
    <button
      onClick={handleDownload}
      disabled={downloading}
      className={className}
      style={style}
      title={dlError || title}
    >
      {downloading ? (
        <span className="opacity-70 flex items-center gap-1">
          <span className="w-3 h-3 border-2 border-t-transparent rounded-full animate-spin"></span> 下载中...
        </span>
      ) : dlError ? (
        <span className="text-[11px] font-medium" style={{ color: "var(--clr-danger)" }}>失败</span>
      ) : (
        children
      )}
    </button>
  );
}

interface ResultViewerProps {
  task: Task | null;
  stepId: string;
  stepLabel: string;
  StepIcon: ComponentType<{ className?: string; size?: number }>;
  taskCache?: Record<string, Task>;
  clusterLevels?: string[];
  projectName?: string;
}

/** 从 localStorage 读取 token */
function getToken(): string {
  if (typeof window === "undefined") return "";
  return getAuthToken() || "";
}

/** 获取任务结果 JSON — 与 QC 标签页一致，走 authedFetch（自带 401 续期/游客兜底） */
async function fetchTaskResult(taskId: string, signal?: AbortSignal): Promise<Record<string, unknown> | null> {
  try {
    const res = await authedFetch(`/api/tasks/${taskId}/result`, signal ? { signal } : undefined);
    if (!res.ok) return null;
    return (await res.json()) as Record<string, unknown>;
  } catch {
    return null;
  }
}

// 由于 WebGL 重构提升了性能，现在所有有步骤均自动加载结果数据
// 不再需要显式点击加载图表按钮。

// 切走再切回来时, 这些"按需子任务"(亚类提取 / 单簇特征分布图 / 双簇对比表)的结果只存在本地
// state, 组件卸载即丢。下面两个辅助函数 + 既有的 fetchTaskResult 用于挂载时从后端恢复:
//   listCompletedTasks 一次拉全部已完成任务(每个组件只请求一次), latestOfStep 客户端挑最近一条。
async function listCompletedTasks(projectId: number): Promise<Task[]> {
  try {
    const list = await apiFetch<{ tasks: Task[] }>(
      `/api/tasks?project_id=${projectId}&status=completed`,
    );
    return list.tasks || [];
  } catch (e) {
    console.warn("[ResultViewer] 拉取已完成任务列表失败, 跳过结果恢复:", e);
    return [];
  }
}

function latestOfStep(tasks: Task[], step: string): Task | undefined {
  return tasks
    .filter((t) => t.step === step)
    .sort(
      (a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime(),
    )[0];
}

// 把后端存的逗号分隔/数组形式的簇参数还原成字符串数组(用于恢复选择项)
function paramToList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map(String);
  if (typeof v === "number" && !Number.isNaN(v)) return [String(v)];
  if (typeof v === "string" && v) return v.split(",").map((s) => s.trim()).filter(Boolean);
  return [];
}

export default function ResultViewer({ task, stepId, stepLabel, StepIcon, taskCache, clusterLevels, projectName }: ResultViewerProps) {
  const [resultData, setResultData] = useState<Record<string, unknown> | null>(null);
  const [loadingResult, setLoadingResult] = useState(false);
  // 自动加载：任务完成后触发
  const [resultRequested, setResultRequested] = useState(false);

  useEffect(() => {
    // task 变化时重置（切换步骤 / 新任务提交时清空）
    setResultData(null);
    setResultRequested(false);
  }, [task?.id]);

  // 所有完成的任务自动加载结果数据
  useEffect(() => {
    if (task?.status === "completed") {
      setResultRequested(true);
    }
  }, [task?.id, task?.status]);

  useEffect(() => {
    if (!resultRequested) return;
    if (!task || task.status !== "completed") return;
    // QC 步骤由 QCResultTabs 自行管理
    if (stepId === "qc") return;
    const controller = new AbortController();
    setLoadingResult(true);
    fetchTaskResult(task.id, controller.signal).then((data) => {
      if (controller.signal.aborted) return;
      setResultData(data);
      setLoadingResult(false);
    });
    return () => controller.abort();
  }, [resultRequested, task?.id, task?.status, stepId]);

  /* ── 没有任务 ── */
  if (!task) {
    return (
      <div className="flex flex-col items-center justify-center py-20" style={{ color: "var(--clr-text-faint)" }}>
        <StepIcon size={48} className="mb-4 opacity-20" />
        <p className="text-sm">选择参数并点击执行按钮开始分析</p>
        <p className="text-xs mt-2" style={{ color: "var(--clr-border)" }}>结果将显示在此区域</p>
      </div>
    );
  }

  /* ── 任务进行中 ── */
  if (task.status === "pending" || task.status === "running") {
    return (
      <div className="flex flex-col items-center justify-center py-20">
        <div className="relative w-16 h-16 mb-6">
          <div className="absolute inset-0 border-2 rounded-full" style={{ borderColor: "var(--clr-border)" }} />
          <div
            className="absolute inset-0 border-2 rounded-full border-t-transparent"
            style={{ borderColor: "var(--clr-amber)", borderTopColor: "transparent", animation: "spin 1s linear infinite" }}
          />
        </div>
        <p className="text-sm font-medium" style={{ color: "var(--clr-amber)" }}>正在执行 {stepLabel}...</p>
        <p className="text-xs mt-2" style={{ color: "var(--clr-text-faint)" }}>{task.progress > 0 ? (task.progress_message || `进度: ${task.progress}%`) : "初始化中..."}</p>
      </div>
    );
  }

  /* ── 任务失败 ── */
  if (task.status === "failed") {
    return (
      <div className="flex flex-col items-center justify-center py-20">
        <div className="w-12 h-12 mb-4 rounded-full flex items-center justify-center" style={{ background: "#FFF3F3", color: "var(--clr-danger)" }}>
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M18 6 6 18M6 6l12 12" /></svg>
        </div>
        <p className="text-sm font-medium mb-2" style={{ color: "var(--clr-danger)" }}>分析失败</p>
        <div className="max-w-md text-center">
          <div className="callout callout-danger text-xs font-mono break-all">{task.error_msg || "未知错误"}</div>
        </div>
        <p className="text-xs mt-4" style={{ color: "var(--clr-text-faint)" }}>请检查参数后重试</p>
      </div>
    );
  }

  /* ── 任务完成 ── */
  const needsResultData = !["qc"].includes(stepId);

  return (
    <ResultErrorBoundary>
      <div className="space-y-4 animate-fade-in">

        {/* QC 步骤直接渲染 tabs，不需要懒加载按钮 */}
        {stepId === "qc" && (
          <QCResultTabs taskId={task.id} token={getToken()} />
        )}

        {needsResultData && resultRequested && loadingResult && (
          <div className="flex items-center gap-2 py-12 justify-center" style={{ color: "var(--clr-text-faint)" }}>
            <div className="w-4 h-4 border-2 rounded-full border-t-transparent animate-spin" style={{ borderColor: "var(--clr-amber)", borderTopColor: "transparent" }} />
            <span className="text-xs">加载可视化数据...</span>
          </div>
        )}

        {/* ── 非 QC 步骤：数据加载后渲染（key={task.id} 隔离不同项目与任务状态） ── */}
        {needsResultData && resultRequested && !loadingResult && (
          <>
            {stepId === "normalize" && resultData && <NormalizeResult key={task.id} data={resultData} taskId={task.id} />}
            {stepId === "reduce"    && <ReduceResult key={task.id} data={resultData} taskId={task.id} />}
            {stepId === "cluster"   && <ClusterResult key={task.id} data={resultData} task={task} />}
            {stepId === "markers"   && <MarkersResult key={task.id} data={resultData} task={task} taskCache={taskCache} clusterLevels={clusterLevels} projectName={projectName} />}
            {stepId === "enrich"    && <EnrichResult key={task.id} data={resultData} taskId={task.id} />}
            {stepId === "wgcna"     && <WGCNAResult key={task.id} data={resultData} taskId={task.id} />}
            {stepId === "annotate" && <AnnotateResult key={task.id} data={resultData} task={task} token={getToken()} />}
            {stepId === "marker_expr" && <MarkerExprResult key={task.id} data={resultData} taskId={task.id} task={task} />}
            {!["qc","normalize","reduce","cluster","markers","enrich","wgcna","annotate","marker_expr"].includes(stepId) && (
              <GenericStepResult key={task.id} data={resultData} stepId={stepId} taskId={task.id} task={task} />
            )}
          </>
        )}
      </div>
    </ResultErrorBoundary>
  );
}

/* ===================================================
   各步骤专属结果子组件
=================================================== */

/** 标准化结果 */
function NormalizeResult({ data, taskId }: { data: Record<string, unknown>; taskId?: string }) {
  const stats = data.stats as { cells?: number; genes?: number; assays?: string[] } | undefined;
  const resultPath = safeString(data.result_path);
  const resultFileName = resultPath ? resultPath.split("/").pop() : null;

  // meta.data 表格（前 100 行样本）
  const metaSample = data.meta_data_sample as Record<string, unknown>[] | undefined;
  const metaTotalRows = (data.meta_data_total_rows as number) ?? 0;
  const [metaPage, setMetaPage] = useState(0);
  const metaPageSize = 10;
  const metaCols = metaSample && metaSample.length > 0 ? Object.keys(metaSample[0]) : [];
  const metaPageData = metaSample ? metaSample.slice(metaPage * metaPageSize, (metaPage + 1) * metaPageSize) : [];
  const metaTotalPages = metaSample ? Math.ceil(metaSample.length / metaPageSize) : 0;

  // 下载辅助
  const handleDownload = async () => {
    if (!resultFileName || !taskId) return;
    const url = `/api/tasks/${taskId}/plot?name=${encodeURIComponent(resultFileName)}`;
    try {
      const res = await authedFetch(url);
      if (!res.ok) throw new Error(`${res.status}`);
      const blob = await res.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = resultFileName;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch { /* 静默失败 */ }
  };

  return (
    <div className="space-y-4">
      {/* 说明横幅 + 下载 RDS 图标 */}
      <div className="callout text-xs" style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "12px" }}>
        <span>SCTransform 标准化完成，细胞数 {stats?.cells?.toLocaleString() ?? "—"}，Assays: {(stats?.assays ?? []).join(", ") || "—"}。</span>
        {resultFileName && (
          <button
            style={{ background: "none", border: "none", cursor: "pointer", padding: "4px", flexShrink: 0, color: "var(--clr-amber)", transition: "color 0.2s" }}
            onClick={handleDownload}
            title={`下载 ${resultFileName}`}
            onMouseEnter={(e) => (e.currentTarget.style.color = "var(--clr-amber-dark)")}
            onMouseLeave={(e) => (e.currentTarget.style.color = "var(--clr-amber)")}
          >
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
          </button>
        )}
      </div>

      {/* 统计卡片 */}
      <div className="grid grid-cols-3 gap-3">
        {[
          { label: "细胞数", value: stats?.cells?.toLocaleString() ?? "—" },
          { label: "基因数", value: stats?.genes?.toLocaleString() ?? "—" },
          { label: "Assays", value: (stats?.assays ?? []).join(", ") || "—" },
        ].map((item) => (
          <div key={item.label} className="p-3 rounded text-center" style={{ background: "var(--clr-bg-alt)", border: "1px solid var(--clr-border)" }}>
            <p className="text-lg font-bold" style={{ color: "var(--clr-amber)" }}>{item.value}</p>
            <p className="text-xs mt-1" style={{ color: "var(--clr-text-faint)" }}>{item.label}</p>
          </div>
        ))}
      </div>

      {/* meta.data 表格 —— 限制宽度防止撑破布局 */}
      {metaSample && metaSample.length > 0 && (
        <div className="space-y-2">
          <div className="card-label">
            meta.data 预览
            <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>
              — 显示前 {Math.min(metaSample.length, 100)} / {metaTotalRows.toLocaleString()} 行
            </span>
          </div>
          <div className="table-wrap" style={{ maxWidth: "100%", overflowX: "auto" }}>
            <table style={{ fontSize: "0.7rem" }}>
              <thead>
                <tr>{metaCols.map(c => <th key={c} style={{ whiteSpace: "nowrap" }}>{c}</th>)}</tr>
              </thead>
              <tbody>
                {metaPageData.map((row, i) => (
                  <tr key={i}>
                    {metaCols.map(c => (
                      <td key={c} style={{
                        whiteSpace: "nowrap",
                        maxWidth: "180px",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        ...(c === "barcode" ? { fontFamily: "var(--font-mono)", color: "var(--clr-amber-dark)" } : {}),
                      }}>
                        {String(row[c] ?? "")}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {/* 分页控件 */}
          {metaTotalPages > 1 && (
            <div className="flex items-center justify-center gap-2 text-xs" style={{ color: "var(--clr-text-muted)" }}>
              <button
                disabled={metaPage === 0}
                onClick={() => setMetaPage(p => p - 1)}
                className="px-2 py-1 rounded"
                style={{ border: "1px solid var(--clr-border)", opacity: metaPage === 0 ? 0.4 : 1 }}
              >
                ‹ 上一页
              </button>
              <span>{metaPage + 1} / {metaTotalPages}</span>
              <button
                disabled={metaPage >= metaTotalPages - 1}
                onClick={() => setMetaPage(p => p + 1)}
                className="px-2 py-1 rounded"
                style={{ border: "1px solid var(--clr-border)", opacity: metaPage >= metaTotalPages - 1 ? 0.4 : 1 }}
              >
                下一页 ›
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/** 清理聚类结果文件名：去掉 .rds 与 _harmony 后缀，保留 cluster 与 R 归档时间戳 */
function cleanClusterBase(raw: string): string {
  return raw.replace(/\.rds$/i, "").replace(/_harmony$/i, "");
}

/** 与 R 侧 clusterCols 保持一致，用于样本占比图的紧凑图例 */
const CLUSTER_COLORS = [
  "#D51F26", "#272E6A", "#208A42", "#89288F", "#F47D2B", "#FEE500", "#8A9FD1", "#C06CAB", "#E6C2DC",
  "#90D5E4", "#89C75F", "#F37B7D", "#9983BD", "#D24B27", "#3BBCA8", "#6E4B9E", "#0C727C", "#7E1416",
  "#D8A767", "#7DD06F", "#844081", "#688EC1", "#C17E73", "#484125", "#6CD3A7", "#597873", "#7B6FD0",
  "#CF4A31", "#D0CD47", "#722A2D", "#CBC594", "#D19EC4", "#5A7E36", "#D4477D", "#403552", "#76D73C",
  "#96CED5", "#CE54D1", "#C48736", "#FFB300", "#803E75", "#FF6800", "#A6BDD7", "#C10020", "#CEA262",
  "#817066", "#007D34", "#F6768E", "#00538A", "#FF7A5C", "#53377A", "#FF8E00", "#B32851", "#F4C800",
  "#7F180D", "#93AA00", "#593315", "#F13A13", "#232C16", "#faa818", "#41a30d", "#fbdf72", "#367d7d",
  "#d33502", "#6ebcbc", "#37526d", "#916848", "#f5b390", "#342739", "#bed678", "#a6d9ee", "#0d74b6",
  "#60824f", "#725ca5", "#e0598b", "#371377", "#7700FF", "#9E0142", "#FF0080", "#DC494C", "#F88D51",
  "#FAD510", "#FFFF5F", "#88CFA4", "#238B45", "#02401B", "#0AD7D3", "#046C9A", "#A2A475", "grey35",
];

const NATURE_CAT = ["#3182BD", "#33B5A5", "#D24B40", "#E28E2C", "#767676", "#272727"];

/** 与 R 侧 nature_cols() 对齐的分类色；样本数超过 6 时按分段线性插值。 */
function natureColors(n: number): string[] {
  if (n <= 0) return [];
  if (n <= NATURE_CAT.length) return NATURE_CAT.slice(0, n);
  const rgb = NATURE_CAT.map(hex => [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16)));
  const last = rgb.length - 1;
  return Array.from({ length: n }, (_, i) => {
    const pos = (i / (n - 1)) * last;
    const lo = Math.min(last - 1, Math.floor(pos));
    const frac = pos - lo;
    const values = rgb[lo].map((v, c) => Math.round(v + (rgb[lo + 1][c] - v) * frac));
    return `#${values.map(v => v.toString(16).padStart(2, "0")).join("")}`;
  });
}

/** 降维结果 — deck.gl 交互式散点图（主），R PNG 可下载 */
function ReduceResult({ data, taskId }: { data: Record<string, unknown> | null; taskId?: string }) {
  const stats   = data?.stats as { method?: string; cells?: number; n_dims?: number } | undefined;
  const method  = (safeString(stats?.method) ?? "UMAP").toUpperCase();

  // R 原版 PNG 预览；下载用用户选择的格式
  const plotPath    = safeString(data?.plot_path);
  const plotDownloadPath = safeString(data?.plot_download_path);
  const plotFileName = plotPath ? plotPath.split("/").pop() : null;
  const plotDownloadFileName = plotDownloadPath ? plotDownloadPath.split("/").pop() : plotFileName;
  const plotSrc     = plotFileName && taskId
    ? `/api/tasks/${taskId}/plot?name=${encodeURIComponent(plotFileName)}`
    : null;
  const plotDownloadSrc = plotDownloadFileName && taskId
    ? `/api/tasks/${taskId}/plot?name=${encodeURIComponent(plotDownloadFileName)}`
    : null;

  // deck.gl 交互式散点图数据（主展示）
  const rawScatter = useMemo(() => safeScatter(data?.scatter_data), [data]);

  return (
    <div className="space-y-3">
      {/* 统计信息 */}
      {stats && (
        <div className="flex flex-wrap gap-4 text-xs" style={{ color: "var(--clr-text-faint)" }}>
          <span>方法：<strong style={{ color: "var(--clr-amber)" }}>{method}</strong></span>
          <span>细胞数：<strong style={{ color: "var(--clr-text)" }}>{stats.cells?.toLocaleString()}</strong></span>
          {stats.n_dims && <span>PCA 维数：<strong style={{ color: "var(--clr-text)" }}>{stats.n_dims}</strong></span>}
        </div>
      )}
      {/* deck.gl 交互式散点图（主展示） */}
      {rawScatter ? (
        <div className="space-y-1">
          <p className="text-xs font-medium" style={{ color: "var(--clr-amber-dark)" }}>
            {method} 可视化
          </p>
          <DeckScatterPlot data={rawScatter} method={method as "UMAP" | "tSNE" | "PCA"} height={520}>
            {plotDownloadSrc && (
              <AuthDownloadLink
                url={plotDownloadSrc}
                filename={plotDownloadFileName || "reduce_plot.png"}
                title="下载 R 原版高清图"
                className="absolute bottom-2 right-2 z-10 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
              >
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              </AuthDownloadLink>
            )}
          </DeckScatterPlot>
        </div>
      ) : plotSrc ? (
        <div className="space-y-1">
          <p className="text-xs font-medium" style={{ color: "var(--clr-amber-dark)" }}>
            {method} 可视化
            <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>— R ggplot2 原版输出</span>
          </p>
          <div className="relative w-full">
            <AuthImg
              src={plotSrc}
              alt={`${method} reduction plot`}
              className="w-full rounded border"
              style={{ border: "1px solid var(--clr-border)", background: "#fff" }}
            />
            <AuthDownloadLink
              url={plotDownloadSrc || plotSrc}
              filename={plotDownloadFileName || plotFileName || "reduce_plot.png"}
              className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
              style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
            >
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
            </AuthDownloadLink>
          </div>
        </div>
      ) : (
        <div className="callout text-xs">降维完成，但坐标数据暂未返回</div>
      )}
    </div>
  );
}

/** 聚类结果 — 完整展示原版 R 脚本所有输出 */
function ClusterResult({ data, task }: { data: Record<string, unknown> | null; task: Task }) {
  const taskId = task.id;
  // ── 统计 ──
  const stats = useMemo(() => {
    const raw = data?.stats;
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return undefined;
    const s = raw as Record<string, unknown>;
    return {
      clusters: safeNumber(s.clusters),
      cluster_levels: asArray(s.cluster_levels).map(String),
      cells: safeNumber(s.cells),
      group_by: safeString(s.group_by),
      group_levels: asArray(s.group_levels).map(String),
      group_colors: asArray(s.group_colors).map(String),
    };
  }, [data?.stats]);
  const clusterLegend = useMemo(
    () => (stats?.cluster_levels ?? []).map((name, i) => ({
      name,
      color: CLUSTER_COLORS[i % CLUSTER_COLORS.length],
    })),
    [stats?.cluster_levels],
  );

  // ── 图片 URL 构建（从 API 响应中动态提取文件名） ──
  // plot_path* 为 PNG 预览；plot_download_path* 为用户选择格式的下载文件
  const imageCacheKey = useRef(Date.now()).current;
  const mkSrc = (name: string) => taskId ? `/api/tasks/${taskId}/plot?name=${encodeURIComponent(name)}&v=${imageCacheKey}` : null;
  const extractName = (val: unknown) => { const s = safeString(val); return s ? s.split("/").pop()! : null; };
  const umapName   = extractName(data?.plot_path)  ?? "plot_cluster.png";
  const sankeyName = extractName(data?.plot_path2) ?? "plot_cluster_sankey.png";
  const groupName  = extractName(data?.plot_path3) ?? "plot_cluster_group.png";
  const umapDownloadName   = extractName(data?.plot_download_path)  ?? umapName;
  const sankeyDownloadName = extractName(data?.plot_download_path2) ?? sankeyName;
  const groupDownloadName  = extractName(data?.plot_download_path3) ?? groupName;
  // meta.data 下载名对齐其它输出文件: 取聚类输出名里的 <项目名>_cluster_<时间戳>_ 前缀
  // (后端命名规则 <项目>_<步骤>_<时间戳>_<内容>.<后缀>), 拼成 ..._meta_data.csv; 取不到则退回通用名
  const metaCsvName = (() => {
    const m = umapName.match(/^(.*_\d{14}_)/);
    return m ? `${m[1]}meta_data.csv` : "meta_data.csv";
  })();
  const umapSrc   = mkSrc(umapName);         // my_distPlot5: Cluster UMAP
  const sankeySrc = mkSrc(sankeyName);       // my_distPlot4: 样本 Cluster 占比图
  const groupSrc  = mkSrc(groupName);        // my_distPlot6: 分组 UMAP
  const umapDownloadSrc   = mkSrc(umapDownloadName);
  const sankeyDownloadSrc = mkSrc(sankeyDownloadName);
  const groupDownloadSrc  = mkSrc(groupDownloadName);

  // ── 表格数据 ──
  type FreqRow = { Cluster?: string; Sample?: string; CellNumber?: number; Freq?: number };
  const clusterNum = asArray<FreqRow>(data?.cluster_num);
  const freqTable  = asArray<FreqRow>(data?.freq_table);

  // meta.data 表格
  const metaSample = asArray<Record<string, unknown>>(data?.meta_data_sample);
  const metaTotalRows = safeNumber(data?.meta_data_total_rows) ?? 0;
  const [metaPage, setMetaPage] = useState(0);
  const metaPageSize = 10;
  const metaCols = metaSample && metaSample.length > 0 ? Object.keys(metaSample[0]) : [];
  const metaPageData = metaSample ? metaSample.slice(metaPage * metaPageSize, (metaPage + 1) * metaPageSize) : [];
  const metaTotalPages = metaSample ? Math.ceil(metaSample.length / metaPageSize) : 0;

  // ── 新增分页状态 ──
  const [clusterNumPage, setClusterNumPage] = useState(0);
  const [freqTablePage, setFreqTablePage] = useState(0);
  const clusterPageSize = 8;
  const freqPageSize = 8;
  const clusterNumPageData = clusterNum.slice(clusterNumPage * clusterPageSize, (clusterNumPage + 1) * clusterPageSize);
  const clusterNumTotalPages = Math.ceil(clusterNum.length / clusterPageSize);
  const freqTablePageData = freqTable.slice(freqTablePage * freqPageSize, (freqTablePage + 1) * freqPageSize);
  const freqTableTotalPages = Math.ceil(freqTable.length / freqPageSize);

  // 提取亚类状态
  const [selectedClusters, setSelectedClusters] = useState<string[]>([]);
  const [submittingSubset, setSubmittingSubset] = useState(false);
  const [subsetError, setSubsetError] = useState<string | null>(null);
  const [subsetTask, setSubsetTask] = useState<Task | null>(null);
  // 用户本次挂载内已手动提取过 → 不再用历史结果覆盖(remount 后 ref 重置, 会重新恢复最新一条)
  const subsetTouchedRef = useRef(false);
  // 是否已经执行过一次历史结果恢复
  const subsetRestoredRef = useRef(false);

  // task 切换时重置恢复标记，允许新任务重新评估历史结果
  useEffect(() => {
    subsetRestoredRef.current = false;
  }, [task?.id]);

  // 挂载时恢复上次"细胞亚类提取"结果(切走再切回来不丢)。
  // 该功能只展示一个 RDS 下载链接(由 subsetTask.result_path 驱动), 没有结果数据可视化,
  // 故只需最近一条已完成任务, 不必再取 /result。
  // 为避免把之前项目/前一次运行的结果带到当前 cluster 步骤，仅当历史任务的 clusters
  // 全部存在于当前 cluster_levels 中时才恢复；且不再自动回填选中状态。
  useEffect(() => {
    if (!task?.project_id) return;
    if (subsetRestoredRef.current) return;
    if (!stats?.cluster_levels?.length) return;
    let alive = true;
    listCompletedTasks(task.project_id)
      .then((tasks) => {
        if (!alive || subsetTouchedRef.current || subsetRestoredRef.current) return;
        const t = latestOfStep(tasks, "subset_cluster");
        if (!t) return;
        const cls = paramToList(t.params?.clusters);
        const currentLevels = new Set(stats.cluster_levels);
        if (cls.length && cls.every(c => currentLevels.has(c))) {
          setSubsetTask(t);
        }
        subsetRestoredRef.current = true;
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [task?.project_id, stats?.cluster_levels]);

  // ── deck.gl 交互式散点图数据 ──
  const rawScatter = useMemo(() => safeScatter(data?.scatter_data), [data]);
  const groupLegend = useMemo(() => {
    const fallbackValues = stats?.group_by === "Group" ? rawScatter?.group : rawScatter?.sample;
    const levels = asArray<string>(stats?.group_levels?.length
      ? stats.group_levels
      : Array.from(new Set(fallbackValues ?? [])).sort());
    const colors = stats?.group_colors?.length ? asArray<string>(stats.group_colors) : natureColors(levels.length);
    return levels.map((name, i) => ({ name, color: colors[i] ?? "#767676" }));
  }, [stats?.group_by, stats?.group_levels, stats?.group_colors, rawScatter]);

  // ── Tab 状态 ──
  type TabId = "interactive" | "stats" | "sankey" | "group" | "metadata" | "subtype";
  const [activeTab, setActiveTab] = useState<TabId>("interactive");
  const [csvError, setCsvError] = useState<string | null>(null);
  const tabs: { id: TabId; label: string }[] = [
    { id: "interactive", label: "Cluster UMAP图" },
    { id: "stats",   label: "结果统计" },
    { id: "sankey",  label: "样本占比图" },
    { id: "group",   label: "分组 UMAP" },
    { id: "metadata", label: "meta.data" },
    { id: "subtype", label: "细胞亚类提取" },
  ];

  // ── 子标题工具 ──
  const SectionTitle = ({ children }: { children: React.ReactNode }) => (
    <p className="text-xs font-semibold mb-2" style={{ color: "var(--clr-amber-dark)" }}>{children}
      <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>— R ggplot2 原版输出</span>
    </p>
  );

  return (
    <div className="space-y-4">
      {/* ── 顶部概览胶囊 ── */}
      {stats && (
        <div className="flex flex-wrap items-center gap-4 text-xs" style={{ color: "var(--clr-text-faint)" }}>
          <span>细胞数：<strong style={{ color: "var(--clr-text)" }}>{stats.cells?.toLocaleString()}</strong></span>
          <span>聚类数：<strong style={{ color: "var(--clr-amber)", fontSize: "1rem" }}>{stats.clusters ?? "—"}</strong></span>
          <span className="break-all">聚类标签：<strong style={{ color: "var(--clr-text)" }}>{(stats.cluster_levels ?? []).join(" · ")}</strong></span>
          {/* 聚类后 RDS 下载 */}
          <AuthDownloadLink
            url={`/api/tasks/${taskId}/plot?name=seurat_clustered.rds`}
            filename={(() => { const rp = safeString(data?.result_path); return rp ? rp.split("/").pop()! : "cluster_harmony.rds"; })()}
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-[11px] font-medium transition-all hover:shadow-sm ml-auto"
            style={{ border: "1px solid var(--clr-border)", color: "var(--clr-amber-dark)", background: "rgba(200,96,25,0.04)" }}
          >
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
            .rds
          </AuthDownloadLink>
        </div>
      )}

      {/* ── Tab 导航 ── */}
      <div className="flex gap-2 flex-wrap">
        {tabs.map(t => (
          <button
            key={t.id}
            onClick={() => setActiveTab(t.id)}
            className="px-3 py-1.5 rounded text-xs font-medium transition-all"
            style={activeTab === t.id
              ? { background: "var(--clr-amber)", color: "#fff", boxShadow: "0 0 8px rgba(200,96,25,0.4)" }
              : { background: "transparent", color: "var(--clr-text-muted)", border: "1px solid var(--clr-border)" }
            }
          >{t.label}</button>
        ))}
      </div>

      {/* ── Tab 0: 交互式 UMAP（deck.gl WebGL） ── */}
      {activeTab === "interactive" && (
        <div className="space-y-1 animate-fade-in">
          {rawScatter ? (
            <>
              <p className="text-xs font-medium" style={{ color: "var(--clr-amber-dark)" }}>
                Cluster UMAP 图
              </p>
              <DeckScatterPlot data={rawScatter} method="UMAP" height={560}>
                {umapDownloadSrc && (
                  <AuthDownloadLink
                    url={umapDownloadSrc}
                    filename={umapDownloadName}
                    title="下载 R 原版高清图"
                    className="absolute bottom-2 right-2 z-10 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                    style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
                  >
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                  </AuthDownloadLink>
                )}
              </DeckScatterPlot>
            </>
          ) : umapSrc ? (
            <>
              <p className="text-xs font-medium" style={{ color: "var(--clr-amber-dark)" }}>
                Cluster UMAP 图
                <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>— R ggplot2 原版输出</span>
              </p>
              <div className="relative w-full">
                <AuthImg
                  src={umapSrc}
                  alt="Cluster UMAP plot"
                  className="w-full rounded border"
                  style={{ border: "1px solid var(--clr-border)", background: "#fff" }}
                />
                <AuthDownloadLink
                  url={umapDownloadSrc || umapSrc}
                  filename={umapDownloadName || umapName}
                  className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                  style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)", zIndex: 20 }}
                >
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                </AuthDownloadLink>
              </div>
            </>
          ) : (
            <div className="callout text-xs">聚类 UMAP 结果未返回</div>
          )}
        </div>
      )}

      {/* ── Tab 1: 结果统计 ── */}
      {activeTab === "stats" && (
        <div className="space-y-5">
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              disabled={clusterNum.length === 0}
              onClick={() => {
                setCsvError(null);
                if (clusterNum.length === 0) return;
                try {
                const cols = Object.keys(clusterNum[0]);
                const hdr = cols.map(escapeCsvCell).join(",");
                const rows = clusterNum.map((r) => cols.map((k) => escapeCsvCell((r as Record<string, unknown>)[k])).join(","));
                const csv = "\uFEFF" + [hdr, ...rows].join("\n");
                const rp = data?.result_path;
                const baseName = cleanClusterBase(typeof rp === "string" ? rp.split("/").pop() ?? "" : "");
                const name = `${baseName}_cluster_num.csv`;
                const blob = new Blob([csv], {type: "text/csv;charset=utf-8"});
                const url = URL.createObjectURL(blob);
                const a = document.createElement("a");
                a.href = url;
                a.download = name;
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
                setTimeout(() => URL.revokeObjectURL(url), 1000);
                } catch(e) { setCsvError("聚类统计导出失败: " + (e instanceof Error ? e.message : String(e))); }
              }}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-[11px] font-medium transition-all hover:shadow-sm disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
              style={{ border: "1px solid var(--clr-border)", color: "var(--clr-amber-dark)", background: "rgba(200,96,25,0.04)" }}
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              聚类统计 .csv
            </button>
            <button
              type="button"
              disabled={freqTable.length === 0}
              onClick={() => {
                setCsvError(null);
                if (freqTable.length === 0) return;
                try {
                const cols = Object.keys(freqTable[0]);
                const hdr = cols.map(escapeCsvCell).join(",");
                const rows = freqTable.map((r) => cols.map((k) => escapeCsvCell((r as Record<string, unknown>)[k])).join(","));
                const csv = "\uFEFF" + [hdr, ...rows].join("\n");
                const rp = data?.result_path;
                const baseName2 = cleanClusterBase(typeof rp === "string" ? rp.split("/").pop() ?? "" : "");
                const name = `${baseName2}_freq_table.csv`;
                const blob = new Blob([csv], {type: "text/csv;charset=utf-8"});
                const url = URL.createObjectURL(blob);
                const a = document.createElement("a");
                a.href = url;
                a.download = name;
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
                setTimeout(() => URL.revokeObjectURL(url), 1000);
                } catch(e) { setCsvError("频率表导出失败: " + (e instanceof Error ? e.message : String(e))); }
              }}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-[11px] font-medium transition-all hover:shadow-sm disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
              style={{ border: "1px solid var(--clr-border)", color: "var(--clr-amber-dark)", background: "rgba(200,96,25,0.04)" }}
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              频率表 .csv
            </button>
            {csvError && (
              <span className="text-xs" style={{ color: "var(--clr-danger)" }}>{csvError}</span>
            )}
          </div>
          {/* 样本聚类数目统计 */}
          <div>
            <p className="text-xs font-semibold mb-2" style={{ color: "var(--clr-amber-dark)" }}>样本聚类数目统计
              <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>— my_cluster_num1()</span>
            </p>
            {clusterNum.length > 0 ? (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Cluster</th><th>Sample</th><th className="text-right">细胞数</th></tr></thead>
                  <tbody>
                    {clusterNumPageData.map((row, i) => (
                      <tr key={i}>
                        <td className="font-mono font-semibold" style={{ color: "var(--clr-amber-dark)" }}>{row.Cluster}</td>
                        <td>{row.Sample}</td>
                        <td className="text-right">{row.CellNumber?.toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : <div className="callout text-xs">数目统计数据暂未返回</div>}
            
            {clusterNumTotalPages > 1 && (
              <div className="flex items-center justify-center gap-2 mt-3 text-xs" style={{ color: "var(--clr-text-muted)" }}>
                <button
                  disabled={clusterNumPage === 0}
                  onClick={() => setClusterNumPage(p => p - 1)}
                  className="px-2 py-1 rounded"
                  style={{ border: "1px solid var(--clr-border)", opacity: clusterNumPage === 0 ? 0.4 : 1 }}
                >‹ 上一页</button>
                <span>{clusterNumPage + 1} / {clusterNumTotalPages}</span>
                <button
                  disabled={clusterNumPage >= clusterNumTotalPages - 1}
                  onClick={() => setClusterNumPage(p => p + 1)}
                  className="px-2 py-1 rounded"
                  style={{ border: "1px solid var(--clr-border)", opacity: clusterNumPage >= clusterNumTotalPages - 1 ? 0.4 : 1 }}
                >下一页 ›</button>
              </div>
            )}
          </div>

          {/* 样本聚类频率统计 */}
          <div>
            <p className="text-xs font-semibold mb-2" style={{ color: "var(--clr-amber-dark)" }}>样本聚类频率统计
              <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>— my_freqTable()</span>
            </p>
            {freqTable.length > 0 ? (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Cluster</th><th>Sample</th><th className="text-right">频率</th></tr></thead>
                  <tbody>
                    {freqTablePageData.map((row, i) => (
                      <tr key={i}>
                        <td className="font-mono font-semibold" style={{ color: "var(--clr-amber-dark)" }}>{row.Cluster}</td>
                        <td>{row.Sample}</td>
                        <td className="text-right font-mono">{row.Freq !== undefined ? (row.Freq * 100).toFixed(2) + "%" : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : <div className="callout text-xs">频率统计数据暂未返回</div>}
            
            {freqTableTotalPages > 1 && (
              <div className="flex items-center justify-center gap-2 mt-3 text-xs" style={{ color: "var(--clr-text-muted)" }}>
                <button
                  disabled={freqTablePage === 0}
                  onClick={() => setFreqTablePage(p => p - 1)}
                  className="px-2 py-1 rounded"
                  style={{ border: "1px solid var(--clr-border)", opacity: freqTablePage === 0 ? 0.4 : 1 }}
                >‹ 上一页</button>
                <span>{freqTablePage + 1} / {freqTableTotalPages}</span>
                <button
                  disabled={freqTablePage >= freqTableTotalPages - 1}
                  onClick={() => setFreqTablePage(p => p + 1)}
                  className="px-2 py-1 rounded"
                  style={{ border: "1px solid var(--clr-border)", opacity: freqTablePage >= freqTableTotalPages - 1 ? 0.4 : 1 }}
                >下一页 ›</button>
              </div>
            )}
          </div>
        </div>
      )}

      {/* ── Tab 2: 样本 Cluster 占比图（my_distPlot4: Sankey + 堆叠柱） ── */}
      {activeTab === "sankey" && (
        <div className="space-y-1">
          <SectionTitle>样本 Cluster 占比图 — Fraction of cell populations (%)</SectionTitle>
          <div className="flex items-start gap-2 w-full">
            <div className="relative flex-1 min-w-0">
              <AuthImg src={sankeySrc} alt="Sample Cluster Proportion"
                className="w-full rounded border" style={{ border: "1px solid var(--clr-border)", background: "#fff" }} />
              {(sankeyDownloadSrc || sankeySrc) && (
                <AuthDownloadLink
                  url={(sankeyDownloadSrc || sankeySrc)!}
                  filename={sankeyDownloadName || sankeyName}
                  className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                  style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
                >
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                </AuthDownloadLink>
              )}
            </div>
            {clusterLegend.length > 0 && (
              <div
                className="shrink-0 rounded border"
                style={{ width: 100, maxHeight: 300, overflowY: "scroll", scrollbarGutter: "stable", background: "#fff", borderColor: "var(--clr-border)" }}
                aria-label="Cluster 图例"
              >
                <div className="sticky top-0 px-2 py-1 text-[9px] font-semibold" style={{ background: "#fff", color: "var(--clr-text)" }}>
                  Cluster
                </div>
                <div className="px-1.5 pb-2 space-y-[2px]">
                  {clusterLegend.map(item => (
                    <div key={item.name} className="flex items-center gap-1 text-[9px] leading-none">
                      <span className="shrink-0 rounded-sm" style={{ width: 9, height: 9, background: item.color }} />
                      <span className="truncate" style={{ color: "var(--clr-text)" }}>{item.name}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {/* ── Tab 4: 分组 Cluster UMAP 图（my_distPlot6） ── */}
      {activeTab === "group" && (
        <div className="space-y-1">
          <SectionTitle>分组 Cluster UMAP 图</SectionTitle>
          <div className="flex items-start gap-2 w-full">
            <div className="relative flex-1 min-w-0">
              <AuthImg src={groupSrc} alt="Group Cluster UMAP"
                className="w-full rounded border" style={{ border: "1px solid var(--clr-border)", background: "#fff" }} />
              {(groupDownloadSrc || groupSrc) && (
                <AuthDownloadLink
                  url={(groupDownloadSrc || groupSrc)!}
                  filename={groupDownloadName || groupName}
                  className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                  style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
                >
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                </AuthDownloadLink>
              )}
            </div>
            <div className="shrink-0 flex flex-col gap-2" style={{ width: 168 }}>
              {groupLegend.length > 0 && (
                <div className="rounded border" style={{ maxHeight: 300, overflowY: "auto", background: "#fff", borderColor: "var(--clr-border)" }}>
                  <div className="sticky top-0 px-2 py-1 text-[10px] font-semibold" style={{ background: "#fff", color: "var(--clr-text)" }}>
                    {stats?.group_by ?? "Sample"}
                  </div>
                  <div className="px-2 pb-2 space-y-[3px]">
                    {groupLegend.map(item => (
                      <div key={item.name} className="flex items-start gap-1 text-[10px] leading-tight">
                        <span className="shrink-0 rounded-full mt-[1px]" style={{ width: 9, height: 9, background: item.color }} />
                        <span className="break-all" style={{ color: "var(--clr-text)" }}>{item.name}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
              {clusterLegend.length > 0 && (
                <div className="rounded border" style={{ maxHeight: 300, overflowY: "auto", background: "#fff", borderColor: "var(--clr-border)" }}>
                  <div className="sticky top-0 px-2 py-1 text-[10px] font-semibold" style={{ background: "#fff", color: "var(--clr-text)" }}>
                    Cluster
                  </div>
                  <div className="px-2 pb-2 space-y-[3px]">
                    {clusterLegend.map(item => (
                      <div key={item.name} className="flex items-center gap-1 text-[10px] leading-tight">
                        <span className="shrink-0 rounded-full" style={{ width: 9, height: 9, background: item.color }} />
                        <span style={{ color: "var(--clr-text)" }}>{item.name}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* ── Tab 4.5: metadata 表格 ── */}
      {activeTab === "metadata" && metaSample && metaSample.length > 0 && (
        <div className="space-y-2">
          <div className="flex gap-3">
            <AuthDownloadLink
              url={`/api/tasks/${taskId}/meta_csv`}
              filename={metaCsvName}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-[11px] font-medium transition-all hover:shadow-sm"
              style={{ border: "1px solid var(--clr-border)", color: "var(--clr-amber-dark)", background: "rgba(200,96,25,0.04)" }}
            >
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              全部 meta.data .csv
            </AuthDownloadLink>
          </div>
          <SectionTitle>
            meta.data 预览
            <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>
              — 显示前 {Math.min(metaSample.length, 100)} / {metaTotalRows.toLocaleString()} 行
            </span>
          </SectionTitle>
          <div className="table-wrap" style={{ maxWidth: "100%", overflowX: "auto" }}>
            <table style={{ fontSize: "0.7rem" }}>
              <thead>
                <tr>{metaCols.map(c => <th key={c} style={{ whiteSpace: "nowrap" }}>{c}</th>)}</tr>
              </thead>
              <tbody>
                {metaPageData.map((row, i) => (
                  <tr key={i}>
                    {metaCols.map(c => (
                      <td key={c} style={{
                        whiteSpace: "nowrap",
                        maxWidth: "180px",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        ...(c === "barcode" ? { fontFamily: "var(--font-mono)", color: "var(--clr-amber-dark)" } : {}),
                      }}>
                        {String(row[c] ?? "")}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {/* 分页控件 */}
          {metaTotalPages > 1 && (
            <div className="flex items-center justify-center gap-2 text-xs" style={{ color: "var(--clr-text-muted)" }}>
              <button
                disabled={metaPage === 0}
                onClick={() => setMetaPage(p => p - 1)}
                className="px-2 py-1 rounded"
                style={{ border: "1px solid var(--clr-border)", opacity: metaPage === 0 ? 0.4 : 1 }}
              >
                ‹ 上一页
              </button>
              <span>{metaPage + 1} / {metaTotalPages}</span>
              <button
                disabled={metaPage >= metaTotalPages - 1}
                onClick={() => setMetaPage(p => p + 1)}
                className="px-2 py-1 rounded"
                style={{ border: "1px solid var(--clr-border)", opacity: metaPage >= metaTotalPages - 1 ? 0.4 : 1 }}
              >
                下一页 ›
              </button>
            </div>
          )}
        </div>
      )}

      {/* ── Tab 5: 细胞亚类提取 ── */}
      {activeTab === "subtype" && (
        <div className="space-y-4">

          {/* 亚类提取 UI */}
          <div className="card mt-4">
            <div className="card-label mb-3">提取亚群 (Subset)</div>
            <p className="text-xs mb-3" style={{ color: "var(--clr-text-muted)" }}>选择一个或多个亚类提取并保存为新的 RDS 文件。</p>
            {stats?.cluster_levels && (
              <div className="flex flex-wrap gap-3 mb-4">
                {stats.cluster_levels.map(cl => (
                  <label key={cl} className="flex items-center gap-1.5 text-xs cursor-pointer select-none">
                    <input 
                      type="checkbox" 
                      className="accent-[#C86019]"
                      checked={selectedClusters.includes(cl)}
                      onChange={(e) => {
                        subsetTouchedRef.current = true;  // 用户改选 → 不让历史恢复覆盖其选择
                        if (e.target.checked) setSelectedClusters(prev => [...prev, cl]);
                        else setSelectedClusters(prev => prev.filter(c => c !== cl));
                      }}
                    />
                    {cl}
                  </label>
                ))}
              </div>
            )}
            
            {subsetError && <div className="callout callout-danger text-xs mb-3">{subsetError}</div>}
            
            {!subsetTask || subsetTask.status === 'completed' || subsetTask.status === 'failed' ? (
              <button
                disabled={selectedClusters.length === 0 || submittingSubset}
                onClick={async () => {
                  if (selectedClusters.length === 0) return;
                  subsetTouchedRef.current = true;  // 用户手动提取 → 阻止历史结果回填覆盖
                  setSubmittingSubset(true);
                  setSubsetError(null);
                  try {
                    const res = await submitTask({
                      project_id: task.project_id,
                      step: "subset_cluster",
                      params: { clusters: selectedClusters }
                    });
                    setSubsetTask(res);
                  } catch (e) {
                    setSubsetError(e instanceof Error ? e.message : "提交提取任务失败");
                  } finally {
                    setSubmittingSubset(false);
                  }
                }}
                className="px-4 py-2 bg-[#C86019] text-white rounded text-xs transition-colors hover:bg-[#b05214] disabled:opacity-50"
              >
                {submittingSubset ? "提交中..." : "提取选中亚群"}
              </button>
            ) : (
              <div className="w-full">
                <ProgressTracker 
                  taskId={subsetTask.id} 
                  stepLabel="亚类提取" 
                  onComplete={() => {
                    // Refresh subsetTask state to get result path
                    getTask(subsetTask.id).then(t => setSubsetTask(t));
                  }} 
                  onError={(err) => setSubsetError(err)}
                />
              </div>
            )}

            {subsetTask?.status === 'completed' && subsetTask.result_path && (
              <div className="mt-4 p-3 rounded" style={{ background: "rgba(45, 138, 86, 0.05)", border: "1px solid rgba(45, 138, 86, 0.2)" }}>
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-2">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#2D8A56" strokeWidth="2" strokeLinecap="round"><polyline points="20 6 9 17 4 12"/></svg>
                    <span className="text-xs font-medium" style={{ color: "#2D8A56" }}>提取完成</span>
                  </div>
                  <AuthDownloadLink 
                    url={`/api/tasks/${subsetTask.id}/plot?name=${encodeURIComponent(subsetTask.result_path.split('/').pop()!)}`}
                    filename={subsetTask.result_path.split('/').pop()!}
                    className="flex items-center gap-1 text-xs px-3 py-1.5 rounded transition-colors hover:bg-white"
                    style={{ color: "#2D8A56", border: "1px solid #C3E6D1" }}
                  >
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                    下载 {subsetTask.result_path.split('/').pop()!}
                  </AuthDownloadLink>
                </div>
              </div>
            )}
          </div>
        </div>
      )}


    </div>
  );
}

// 仅记录本页面会话内用户主动生成过的按需图表任务。
// 首次进入标签页不自动恢复历史结果；切到其它步骤再回来时仍可恢复本次生成的结果。
// step key → 实际完成的任务 ID，避免同项目多条分析任务时恢复到另一条任务的结果。
const markersSessionRuns = new Map<string, string>();

/** 差异基因结果 */
function MarkersResult({ task, data, taskCache, clusterLevels: parentClusterLevels, projectName }: { task: Task; data: Record<string, unknown> | null; taskCache?: Record<string, Task>; clusterLevels?: string[]; projectName?: string }) {
  // 动态列表方式（与 meta.data 一致），兼容 R 返回的任意字段名
  type GeneRow = Record<string, unknown>;
  const topGenes = (data?.top_genes ?? []) as GeneRow[];
  const stats    = data?.stats as { total_deg?: number; clusters_analyzed?: string; group_by?: string } | undefined;
  // groupPrefix 在 analyzedClusters 定义后计算

  // 动态提取列名（优先排序常用列）
  const preferredOrder = ["gene", "Cluster", "CellType", "avg_log2FC", "p_val", "p_val_adj", "pct.1", "pct.2"];
  const geneCols = useMemo(() => {
    if (topGenes.length === 0) return [];
    const allKeys = Array.from(new Set(topGenes.flatMap(row => Object.keys(row))));
    const ordered = preferredOrder.filter(k => allKeys.includes(k));
    const rest = allKeys.filter(k => !preferredOrder.includes(k));
    return [...ordered, ...rest];
  }, [topGenes]);

  // 筛选与排序辅助函数
  const [tab1Search, setTab1Search] = useState("");
  const [tab1Sort, setTab1Sort] = useState<{ key: string; dir: "asc" | "desc" } | null>(null);
  const [tab4Search, setTab4Search] = useState("");
  const [tab4Sort, setTab4Sort] = useState<{ key: string; dir: "asc" | "desc" } | null>(null);

  const filterAndSortRows = (
    rows: GeneRow[],
    query: string,
    sortSpec: { key: string; dir: "asc" | "desc" } | null,
  ): GeneRow[] => {
    const q = query.trim().toLowerCase();
    const filtered = q
      ? rows.filter((r) =>
          ["gene", "gene_id", "Cluster", "CellType"].some((k) => {
            const v = r[k];
            return v !== null && v !== undefined && String(v).toLowerCase().includes(q);
          }),
        )
      : rows;
    if (!sortSpec) return filtered;
    const { key, dir } = sortSpec;
    return [...filtered].sort((a, b) => {
      const va = a[key];
      const vb = b[key];
      const emptyA = va === null || va === undefined || va === "";
      const emptyB = vb === null || vb === undefined || vb === "";
      if (emptyA && emptyB) return 0;
      if (emptyA) return 1;
      if (emptyB) return -1;
      const na = typeof va === "number" ? va : Number(va);
      const nb = typeof vb === "number" ? vb : Number(vb);
      if (Number.isFinite(na) && Number.isFinite(nb)) {
        return dir === "asc" ? na - nb : nb - na;
      }
      const cmp = String(va).localeCompare(String(vb), undefined, {
        numeric: true,
        sensitivity: "base",
      });
      return dir === "asc" ? cmp : -cmp;
    });
  };

  const toggleSort = (
    current: { key: string; dir: "asc" | "desc" } | null,
    key: string,
  ): { key: string; dir: "asc" | "desc" } => {
    if (current?.key === key) {
      return { key, dir: current.dir === "asc" ? "desc" : "asc" };
    }
    const defaultDesc = key === "avg_log2FC" || key === "pct.1" || key === "pct.2";
    return { key, dir: defaultDesc ? "desc" : "asc" };
  };

  // 分页（在筛选与排序后切页）
  const [genePage, setGenePage] = useState(0);
  const genePageSize = 10;
  const filteredTopGenes = useMemo(
    () => filterAndSortRows(topGenes, tab1Search, tab1Sort),
    [topGenes, tab1Search, tab1Sort],
  );
  useEffect(() => {
    setGenePage(0);
  }, [tab1Search, tab1Sort]);
  const genePageData = filteredTopGenes.slice(genePage * genePageSize, (genePage + 1) * genePageSize);
  const geneTotalPages = Math.ceil(filteredTopGenes.length / genePageSize);

  // 从 API 响应中动态提取图片文件名
  const dotplotPath = safeString(data?.plot_path);
  const dotplotName = dotplotPath ? dotplotPath.split("/").pop()! : "plot_markers_dotplot.png";
  const heatmapPath = safeString(data?.heatmap_path);
  const heatmapName = heatmapPath ? heatmapPath.split("/").pop()! : "plot_markers_heatmap.png";
  const csvPath     = safeString(data?.result_path);
  const csvName     = (() => { const p = typeof csvPath === 'string' ? csvPath : (Array.isArray(csvPath) ? csvPath[0] : null); return typeof p === 'string' ? p.split('/').pop()! : 'diff_genes.csv'; })();

  const dotplotSrc = task ? `/api/tasks/${task.id}/plot?name=${encodeURIComponent(dotplotName)}` : null;
  const heatmapSrc = task ? `/api/tasks/${task.id}/plot?name=${encodeURIComponent(heatmapName)}` : null;

  // ----- 聚类列表 -----
  const analyzedClusters = useMemo(() => {
    const raw = safeString(data?.clusters_analyzed);
    if (!raw || raw === "All" || raw === "所有聚类") {
      // 优先从 markers 结果的 cluster_labels 取
      const allC = safeString(data?.cluster_labels);
      if (allC) return allC.split(/[,·]/).map(s => s.trim()).filter(Boolean);
      // 回退：从父组件传入的聚类步骤 cluster_levels 取
      if (parentClusterLevels && parentClusterLevels.length > 0) return parentClusterLevels;
      // 最终回退：从 top_genes 数据的 Cluster 列提取唯一值
      if (topGenes.length > 0) {
        const unique = [...new Set(topGenes.map(r => String(r.Cluster ?? "")).filter(Boolean))];
        if (unique.length > 0) return unique;
      }
      return [];
    }
    return raw.split(",").map(s => s.trim()).filter(Boolean);
  }, [data, topGenes, parentClusterLevels]);

  // 根据 group_by 决定前缀：CellType 时不加前缀（细胞类型名自带含义），否则显示"Cluster"
  // 对于没有 group_by 字段的旧结果，从 analyzedClusters 内容推断
  const groupPrefix = stats?.group_by === "CellType" ||
    (analyzedClusters.length > 0 && analyzedClusters[0] && !/^C\d+$/.test(analyzedClusters[0]))
    ? "" : "Cluster ";

  // getToken 便捷函数
  const getToken = () => {
    if (typeof window === "undefined") return "";
    return getAuthToken() || "";
  };

  // Tab 定义
  const TABS = ["全局差异表", "大盘基因图", "单簇特征分布图", "双簇对比表"];
  const [activeTab, setActiveTab] = useState(0);

  // Tab 3 State — 多选（草稿勾选态与已生成展示态隔离）
  const [tab3Selected, setTab3Selected] = useState<string[]>([]);
  const [tab3AppliedClusters, setTab3AppliedClusters] = useState<string[]>([]);
  const [tab3TaskId, setTab3TaskId] = useState<string | null>(null);
  const [tab3Task, setTab3Task] = useState<Task | null>(null);
  const [tab3Data, setTab3Data] = useState<Record<string, unknown> | null>(null);
  const [tab3Loading, setTab3Loading] = useState(false);
  const [tab3Error, setTab3Error] = useState<string | null>(null);
  const [tab3PlotMode, setTab3PlotMode] = useState<'feature' | 'vln'>('feature');

  // 自定义基因 — 基因自动补全
  const [customGenes, setCustomGenes] = useState<string[]>([]);
  const [allGenes, setAllGenes] = useState<string[]>([]);
  const [genesLoading, setGenesLoading] = useState(false);
  const [genesFetched, setGenesFetched] = useState(false);

  // 当用户切换到 Tab 3 时，自动加载基因列表（仅首次）
  useEffect(() => {
    if (activeTab === 2 && !genesFetched && task?.project_id) {
      const controller = new AbortController();
      setGenesLoading(true);
      authedFetch(`/api/projects/${task.project_id}/genes`, { signal: controller.signal })
        .then((r) => (r.ok ? r.json() : Promise.reject(r.statusText)))
        .then((data) => {
          if (controller.signal.aborted) return;
          setAllGenes(data.genes || []);
          setGenesFetched(true);
        })
        .catch(() => { /* 静默失败，用户仍可使用 top N 功能 */ })
        .finally(() => {
          if (!controller.signal.aborted) setGenesLoading(false);
        });
      return () => controller.abort();
    }
  }, [activeTab, genesFetched, task?.project_id]);

  // Tab 4 State — 多选（草稿勾选态与已生成展示态隔离）
  const [tab4G1, setTab4G1] = useState<string[]>([]);
  const [tab4G2, setTab4G2] = useState<string[]>([]);
  const [tab4AppliedPair, setTab4AppliedPair] = useState<{ g1: string[]; g2: string[] } | null>(null);
  const [tab4TaskId, setTab4TaskId] = useState<string | null>(null);
  const [tab4Task, setTab4Task] = useState<Task | null>(null);
  const [tab4Data, setTab4Data] = useState<GeneRow[] | null>(null);
  const [tab4Loading, setTab4Loading] = useState(false);
  const [tab4Error, setTab4Error] = useState<string | null>(null);
  const [tab4Volcano, setTab4Volcano] = useState<VolcanoPoint[] | null>(null);
  // 用户本次挂载内已手动计算过 → 不再用历史结果覆盖(remount 后 ref 重置, 会重新恢复最新一条)。
  // tab3/tab4 各一把: 只算了单簇图不应连带挡住双簇表的历史恢复, 反之亦然。
  const tab3TouchedRef = useRef(false);
  const tab4TouchedRef = useRef(false);
  const markerRunKey = (step: string) => `${task.project_id}:${task.id}:${step}`;

  // 挂载时恢复上次"单簇特征分布图"(plot_markers) / "双簇对比表"(markers_pairwise) 的计算结果,
  // 切走再切回来不丢。只恢复本页面会话内用户主动生成过的标签页；首次进入不展示历史结果。
  // 只拉一次已完成任务列表, 再分别取两个 step 的结果。
  // tab3/tab4TouchedRef: 对应 tab 本次挂载内已手动计算则该 tab 恢复跳过(数据 + 选择项一致);
  // 每次 await 后都重新检查 alive/ref, 避免卸载或抢跑后仍 setState。
  useEffect(() => {
    if (!task?.project_id) return;
    const restoreTab3TaskId = markersSessionRuns.get(markerRunKey("plot_markers"));
    const restoreTab4TaskId = markersSessionRuns.get(markerRunKey("markers_pairwise"));
    if (!restoreTab3TaskId && !restoreTab4TaskId) return;
    let alive = true;
    listCompletedTasks(task.project_id)
      .then(async (tasks) => {
        if (!alive) return;
        const pm = restoreTab3TaskId
          ? tasks.find((candidate) => candidate.id === restoreTab3TaskId)
          : undefined;
        if (restoreTab3TaskId && pm && !tab3TouchedRef.current) {
          // 各 tab 独立 try: 一个 tab 恢复失败不应阻断另一个(fetchTaskResult 现已内部吞错,
          // 此处再包一层防御, 万一日后改了其签名也不会连带挂掉另一 tab)
          try {
            const res = await fetchTaskResult(pm.id);
            if (alive && !tab3TouchedRef.current && res) {
              setTab3Data(res);
              setTab3Task(pm);
              setTab3TaskId(pm.id);
              const cl = paramToList(pm.params?.cluster);
              if (cl.length) {
                setTab3Selected(cl);
                setTab3AppliedClusters(cl);
              }
            }
          } catch { /* best-effort: 跳过单簇图恢复 */ }
        }
        if (!alive) return;
        const mp = restoreTab4TaskId
          ? tasks.find((candidate) => candidate.id === restoreTab4TaskId)
          : undefined;
        if (restoreTab4TaskId && mp && !tab4TouchedRef.current) {
          try {
            const res = await fetchTaskResult(mp.id);
            if (alive && !tab4TouchedRef.current && res) {
              setTab4Data((res.top_genes ?? []) as GeneRow[]);
              setTab4Task(mp);
              setTab4TaskId(mp.id);
              const vd = res.volcano_data;
              setTab4Volcano(Array.isArray(vd) && vd.length > 0 ? (vd as VolcanoPoint[]) : null);
              const c1 = paramToList(mp.params?.cluster_1);
              const c2 = paramToList(mp.params?.cluster_2);
              if (c1.length) setTab4G1(c1);
              if (c2.length) setTab4G2(c2);
              if (c1.length && c2.length) setTab4AppliedPair({ g1: c1, g2: c2 });
            }
          } catch { /* best-effort: 跳过双簇表恢复 */ }
        }
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [task?.project_id, task?.id]);

  // 格式化单元格值
  const fmtCell = (val: unknown): string => {
    if (val === null || val === undefined) return "";
    if (typeof val === "number") {
      if (Math.abs(val) < 0.001 && val !== 0) return val.toExponential(2);
      return Number.isInteger(val) ? String(val) : val.toFixed(3);
    }
    return String(val);
  };

  /* ========== Sub-task runner ========== */
  const runSubTask = async (
    step: string,
    params: Record<string, unknown>,
    setLoader: (v: boolean) => void,
    setError: (v: string | null) => void,
    onSuccess: (taskId: string, result: any, completedTask: Task) => void,
  ) => {
    // 用户手动计算 → 按 step 阻止对应 tab 的历史结果回填覆盖
    if (step === "plot_markers") tab3TouchedRef.current = true;
    else if (step === "markers_pairwise") tab4TouchedRef.current = true;
    setLoader(true);
    setError(null);
    try {
      const res = await authedFetch("/api/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ project_id: task.project_id, step, params })
      });
      if (!res.ok) {
        const payload = await res.json().catch(() => null) as { detail?: unknown; message?: unknown } | null;
        const detail = payload?.detail ?? payload?.message;
        const reason = typeof detail === "string" ? detail : detail ? JSON.stringify(detail) : res.statusText;
        throw new Error(`提交失败: ${reason}`);
      }
      const t = await res.json();

      const pollTask = async (id: string): Promise<Task> => {
        const r = await authedFetch(`/api/tasks/${id}`);
        const fresh = await r.json();
        if (fresh.status === "failed") throw new Error(fresh.error_msg || "任务失败");
        if (fresh.status === "completed") return fresh;
        await new Promise(r => setTimeout(r, 2000));
        return pollTask(id);
      };

      const completedTask = await pollTask(t.id);

      const rRes = await authedFetch(`/api/tasks/${t.id}/result`);
      const finalResult = await rRes.json();
      onSuccess(t.id, finalResult, completedTask);
    } catch(err: any) {
      setError(err.message);
    } finally {
      setLoader(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex border-b" style={{ borderColor: 'var(--clr-border)' }}>
        {TABS.map((t, i) => (
          <button
            key={i}
            onClick={() => setActiveTab(i)}
            className={`px-4 py-2 text-sm font-medium transition-colors border-b-2`}
            style={{ 
              borderColor: activeTab === i ? 'var(--clr-amber)' : 'transparent',
              color: activeTab === i ? 'var(--clr-amber-dark)' : 'var(--clr-text-muted)'
            }}
          >
            {t}
          </button>
        ))}
      </div>

      <div className="pt-2">
        {/* Tab 1: 全局差异表（动态列 + 分页，同 meta.data 样式） */}
        {activeTab === 0 && (
          <div className="space-y-3 animate-fade-in">
             {stats && (
              <div className="flex gap-4 text-xs" style={{ color: "var(--clr-text-faint)" }}>
                <span>共 <strong style={{ color: "var(--clr-amber)" }}>{stats.total_deg}</strong> 个差异基因</span>
                <span>分析聚类：<strong style={{ color: "var(--clr-text)" }}>{stats.clusters_analyzed}</strong></span>
              </div>
            )}
            {topGenes.length > 0 ? (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="card-label">
                    差异基因预览
                    <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>
                      — {tab1Search.trim() ? `匹配 ${filteredTopGenes.length} / ${topGenes.length} 行` : `显示前 ${topGenes.length} 行`}
                    </span>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <input
                      type="text"
                      value={tab1Search}
                      onChange={(e) => setTab1Search(e.target.value)}
                      placeholder="搜索基因名 / Gene ID / 聚类..."
                      className="text-xs px-2.5 py-1 rounded border bg-white focus:outline-none"
                      style={{ borderColor: "var(--clr-border)", color: "var(--clr-text)", width: 210 }}
                    />
                    {tab1Search && (
                      <button
                        type="button"
                        onClick={() => setTab1Search("")}
                        className="text-xs px-2 py-1 rounded hover:bg-stone-100"
                        style={{ color: "var(--clr-text-muted)" }}
                        title="清除筛选"
                      >
                        ✕
                      </button>
                    )}
                  </div>
                </div>
                <div className="table-wrap" style={{ maxWidth: "100%", overflowX: "auto" }}>
                  <table style={{ fontSize: "0.7rem" }}>
                    <thead>
                      <tr>
                        {geneCols.map((c) => {
                          const active = tab1Sort?.key === c;
                          return (
                            <th
                              key={c}
                              onClick={() => setTab1Sort((prev) => toggleSort(prev, c))}
                              style={{ whiteSpace: "nowrap", cursor: "pointer", userSelect: "none" }}
                              title="点击按此列排序"
                            >
                              {c.toUpperCase()}
                              <span className="ml-1 opacity-70">
                                {active ? (tab1Sort?.dir === "asc" ? "↑" : "↓") : "↕"}
                              </span>
                            </th>
                          );
                        })}
                      </tr>
                    </thead>
                    <tbody>
                      {genePageData.length > 0 ? (
                        genePageData.map((row, i) => (
                          <tr key={i}>
                            {geneCols.map((c) => (
                              <td
                                key={c}
                                style={{
                                  whiteSpace: "nowrap",
                                  maxWidth: "180px",
                                  overflow: "hidden",
                                  textOverflow: "ellipsis",
                                  ...(c === "gene_id" ? { fontFamily: "var(--font-mono)", color: "var(--clr-amber-dark)" } : {}),
                                }}
                              >
                                {fmtCell(row[c])}
                              </td>
                            ))}
                          </tr>
                        ))
                      ) : (
                        <tr>
                          <td colSpan={Math.max(1, geneCols.length)} className="text-center py-4" style={{ color: "var(--clr-text-faint)" }}>
                            未找到匹配的差异基因
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
                {/* 分页控件 */}
                {geneTotalPages > 1 && (
                  <div className="flex items-center justify-center gap-2 text-xs" style={{ color: "var(--clr-text-muted)" }}>
                    <button
                      disabled={genePage === 0}
                      onClick={() => setGenePage(p => p - 1)}
                      className="px-2 py-1 rounded"
                      style={{ border: "1px solid var(--clr-border)", opacity: genePage === 0 ? 0.4 : 1 }}
                    >
                      ‹ 上一页
                    </button>
                    <span>{genePage + 1} / {geneTotalPages}</span>
                    <button
                      disabled={genePage >= geneTotalPages - 1}
                      onClick={() => setGenePage(p => p + 1)}
                      className="px-2 py-1 rounded"
                      style={{ border: "1px solid var(--clr-border)", opacity: genePage >= geneTotalPages - 1 ? 0.4 : 1 }}
                    >
                      下一页 ›
                    </button>
                  </div>
                )}
              </div>
            ) : (
              <div className="callout text-xs">差异基因表数据暂未返回</div>
            )}
            <div className="mt-4">
              <AuthDownloadLink 
                url={`/api/tasks/${task.id}/plot?name=${encodeURIComponent(csvName)}`} 
                filename={csvName}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded transition-colors text-white"
                style={{ background: "var(--clr-amber)" }}
              >
                下载完整差异基因表 (.csv)
              </AuthDownloadLink>
            </div>
          </div>
        )}

        {/* Tab 2: 大盘基因图 */}
        {activeTab === 1 && (
          <div className="space-y-6 animate-fade-in flex flex-col items-center">
            <div className="w-full flex-col flex items-center">
              <p className="text-sm font-semibold mb-2 self-start" style={{ color: 'var(--clr-text)' }}>各聚类显著差异基因点图 (DotPlot)</p>
              {dotplotSrc && (
                <div className="relative w-full max-w-4xl">
                  <AuthImg src={dotplotSrc} alt="DotPlot" className="w-full border rounded shadow-sm" style={{ borderColor: 'var(--clr-border)' }} />
                  <AuthDownloadLink
                    url={dotplotSrc}
                    filename={dotplotName}
                    className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                    style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
                  >
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                  </AuthDownloadLink>
                </div>
              )}
            </div>
            <div className="w-full h-px" style={{ background: 'var(--clr-border)' }}></div>
            <div className="w-full flex-col flex items-center">
              <p className="text-sm font-semibold mb-2 self-start" style={{ color: 'var(--clr-text)' }}>各聚类显著差异基因热图 (Heatmap) (需要 ntop 增加才有明显表现)</p>
              {heatmapSrc && (
                <div className="relative w-full max-w-4xl">
                  <AuthImg src={heatmapSrc} alt="Heatmap" className="w-full border rounded shadow-sm" style={{ borderColor: 'var(--clr-border)' }} />
                  <AuthDownloadLink
                    url={heatmapSrc}
                    filename={heatmapName}
                    className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                    style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
                  >
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                  </AuthDownloadLink>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Tab 3: 聚类特征分布图（多选下拉 + 自定义基因） */}
        {activeTab === 2 && (
          <div className="space-y-4 animate-fade-in">
             <div className="bg-stone-50 p-4 rounded border flex flex-col items-center space-y-4" style={{ borderColor: 'var(--clr-border)' }}>
               {/* 第一行：聚类选择 */}
               <div className="w-full max-w-2xl">
                 <label className="text-xs font-medium mb-1.5 block" style={{ color: "var(--clr-text-muted)" }}>
                   选择{groupPrefix ? "聚类群" : "细胞类型"}
                 </label>
                 <MultiSelectDropdown
                   options={analyzedClusters}
                   selected={tab3Selected}
                   onChange={setTab3Selected}
                   renderLabel={c => `${groupPrefix}${c}`}
                   placeholder={`点击选择${groupPrefix ? "聚类" : "细胞类型"}…`}
                 />
               </div>
               
               {/* 第二行：自定义基因输入 */}
               <div className="w-full max-w-2xl">
                 <label className="text-xs font-medium mb-1.5 block" style={{ color: 'var(--clr-text-muted)' }}>
                   自定义关注基因 <span className="font-normal">（可选，会追加到 Top N 结果中）</span>
                 </label>
                 <GeneAutocomplete
                   allGenes={allGenes}
                   selected={customGenes}
                   onChange={setCustomGenes}
                   loading={genesLoading}
                   placeholder="输入基因名搜索，如 FOXP3, CD4…"
                 />
               </div>

               {/* 按钮 */}
               <button 
                 onClick={() => {
                   const submittedClusters = [...tab3Selected];
                   const clusterStr = submittedClusters.join(',');
                   const customStr = customGenes.join(',');
                   runSubTask("plot_markers", { ...task.params, cluster: clusterStr, custom_genes: customStr, group_by: !groupPrefix ? "CellType" : (task.params?.group_by ?? "Cluster") }, setTab3Loading, setTab3Error, (tid: string, res: any, completedTask: Task) => {
                     markersSessionRuns.set(markerRunKey("plot_markers"), tid);
                     setTab3TaskId(tid);
                     setTab3Task(completedTask);
                     setTab3Data(res);
                     setTab3AppliedClusters(submittedClusters);
                   });
                 }}
                 disabled={tab3Loading || tab3Selected.length === 0}
                 className="px-6 py-2 text-white text-sm rounded shadow-sm hover:opacity-90 transition-opacity disabled:opacity-50 mt-2"
                 style={{ background: 'var(--clr-amber)' }}
               >
                 {tab3Loading ? "计算中..." : "生成表达特征图"}
               </button>
             </div>
             
             {tab3Error && <div className="callout callout-danger text-xs">{tab3Error}</div>}
             
             {tab3TaskId && tab3Task && tab3AppliedClusters.length > 0 && !tab3Loading && !tab3Error && (
               <div className="mt-4 w-full animate-fade-in">
                 <div className="flex gap-2 mb-4">
                   {([['feature', 'FeaturePlot 特征图 (UMAP)'], ['vln', 'VlnPlot 小提琴图 (Expression)']] as const).map(([mode, label]) => (
                     <button
                       key={mode}
                       onClick={() => setTab3PlotMode(mode)}
                       className="px-3 py-1.5 text-xs font-medium rounded-full transition-all"
                       style={tab3PlotMode === mode
                         ? { background: 'var(--clr-amber)', color: '#fff', boxShadow: '0 2px 8px rgba(200,96,25,0.3)' }
                         : { background: 'rgba(200,96,25,0.06)', color: 'var(--clr-text-muted)', border: '1px solid var(--clr-border)' }
                       }
                     >{label}</button>
                   ))}
                 </div>
                 {/* 为每个已生成图片的 cluster 渲染图片（不受草稿勾选变更影响） */}
                 {tab3AppliedClusters.map(cl => {
                   // 这里的 featureName 和 vlnName 是用于请求图片 src 的 canonical 名称
                   const fmt = (task.params?.plot_format as string) || "png";
                   const featureName = `plot_markers_feature_${cl}.${fmt}`;
                   const vlnName = `plot_markers_vln_${cl}.${fmt}`;
                   const featureSrc = `/api/tasks/${tab3TaskId}/plot?name=${encodeURIComponent(featureName)}`;
                   const vlnSrc = `/api/tasks/${tab3TaskId}/plot?name=${encodeURIComponent(vlnName)}`;
                   
                   // 优先用 R 引擎返回的归档文件名（处理 jsonlite 单值数组包装）
                   const pps = tab3Data?.plot_paths as Record<string, {feature: string | string[]; vln: string | string[]}> | undefined;
                   const fRaw: string | string[] | undefined = pps?.[cl]?.feature;
                   const vRaw: string | string[] | undefined = pps?.[cl]?.vln;
                   const fp = Array.isArray(fRaw) ? fRaw[0] : fRaw;
                   const vp = Array.isArray(vRaw) ? vRaw[0] : vRaw;
                   const stripPlotTag = (name: string) => name.replace(/plot_markers_/g, "markers_");
                   const downloadFeatureName = stripPlotTag(typeof fp === 'string' ? fp.split('/').pop()! : `plot_markers_feature_${cl}.${fmt}`);
                   const downloadVlnName = stripPlotTag(typeof vp === 'string' ? vp.split('/').pop()! : `plot_markers_vln_${cl}.${fmt}`);
                   
                   return (
                   <div key={cl} className="mb-6">
                     <h4 className="text-xs font-semibold mb-2 px-1" style={{ color: 'var(--clr-text-muted)' }}>Cluster {cl}</h4>
                     {tab3PlotMode === 'feature' && (
                       <>
                         <div className="relative w-full max-w-4xl mx-auto">
                           <AuthImg src={featureSrc} alt={`Feature Plot ${cl}`} className="w-full border rounded shadow-sm bg-white block" />
                           <AuthDownloadLink url={featureSrc} filename={downloadFeatureName}
                             className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                             style={{ background: 'rgba(255,255,255,0.92)', boxShadow: '0 2px 8px rgba(0,0,0,0.10)', color: 'var(--clr-amber)' }}
                           >
                             <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                           </AuthDownloadLink>
                         </div>
                       </>
                     )}
                     {tab3PlotMode === 'vln' && (
                       <>
                         <div className="relative w-full max-w-4xl mx-auto">
                           <AuthImg src={vlnSrc} alt={`Vln Plot ${cl}`} className="w-full border rounded shadow-sm bg-white block" />
                           <AuthDownloadLink url={vlnSrc} filename={downloadVlnName}
                             className="absolute bottom-3 right-3 inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                             style={{ background: 'rgba(255,255,255,0.92)', boxShadow: '0 2px 8px rgba(0,0,0,0.10)', color: 'var(--clr-amber)' }}
                           >
                             <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                           </AuthDownloadLink>
                         </div>
                       </>
                     )}
                   </div>);
                   })}
               </div>
             )}
          </div>
        )}

        {/* Tab 4: 分组对比（多选下拉） */}
        {activeTab === 3 && (
          <div className="space-y-4 animate-fade-in">
             <div className="bg-stone-50 p-4 rounded border flex flex-col items-center space-y-4" style={{ borderColor: 'var(--clr-border)' }}>
               <div className="w-full max-w-3xl grid grid-cols-[1fr_auto_1fr] gap-3 items-end">
                 {/* Group 1 */}
                 <div>
                   <label className="text-xs font-medium flex items-baseline gap-1.5 mb-1.5" style={{ color: 'var(--clr-text-muted)' }}>
                     <span className="shrink-0">组一 (Group 1)</span>
                     {tab4G1.length > 0 && (
                       <span>{tab4G1.map(c => `${groupPrefix}${c}`).join(', ')}</span>
                     )}
                   </label>
                   <MultiSelectDropdown
                     options={analyzedClusters}
                     selected={tab4G1}
                     onChange={setTab4G1}
                     renderLabel={c => `${groupPrefix}${c}`}
                     placeholder={`选择组一${groupPrefix ? "聚类" : "细胞类型"}…`}
                   />
                 </div>
                 <span className="text-stone-400 font-bold text-lg mb-1.5">vs</span>
                 {/* Group 2 */}
                 <div>
                   <label className="text-xs font-medium flex items-baseline gap-1.5 mb-1.5" style={{ color: 'var(--clr-text-muted)' }}>
                     <span className="shrink-0">组二 (Group 2)</span>
                     {tab4G2.length > 0 && (
                       <span>{tab4G2.map(c => `${groupPrefix}${c}`).join(', ')}</span>
                     )}
                   </label>
                   <MultiSelectDropdown
                     options={analyzedClusters}
                     selected={tab4G2}
                     onChange={setTab4G2}
                     renderLabel={c => `${groupPrefix}${c}`}
                     placeholder={`选择组二${groupPrefix ? "聚类" : "细胞类型"}…`}
                   />
                 </div>
               </div>

               <button 
                 onClick={() => {
                   const submittedPair = { g1: [...tab4G1], g2: [...tab4G2] };
                   const g1Str = submittedPair.g1.join(',');
                   const g2Str = submittedPair.g2.join(',');
                   runSubTask("markers_pairwise", { ...task.params, cluster_1: g1Str, cluster_2: g2Str, group_by: !groupPrefix ? "CellType" : (task.params?.group_by ?? "Cluster") }, setTab4Loading, setTab4Error, (tid: string, res: any, completedTask: Task) => {
                       markersSessionRuns.set(markerRunKey("markers_pairwise"), tid);
                       setTab4TaskId(tid);
                       setTab4Task(completedTask);
                       setTab4AppliedPair(submittedPair);
                       setTab4Data((res.top_genes ?? []) as GeneRow[]);
                       // 火山图数据
                       const vd = res.volcano_data;
                       if (Array.isArray(vd) && vd.length > 0) {
                         setTab4Volcano(vd as VolcanoPoint[]);
                       } else {
                         setTab4Volcano(null);
                       }
                   });
                 }}
                 disabled={tab4Loading || tab4G1.length === 0 || tab4G2.length === 0 || (tab4G1.length === 1 && tab4G2.length === 1 && tab4G1[0] === tab4G2[0])}
                 className="px-6 py-2 text-white text-sm rounded shadow-sm hover:opacity-90 transition-opacity disabled:opacity-50 mt-2"
                 style={{ background: 'var(--clr-amber)' }}
               >
                 {tab4Loading ? "对比计算中..." : "进行分组差异分析"}
               </button>
             </div>
             
             {tab4Error && <div className="callout callout-danger text-xs">{tab4Error}</div>}
             
             {tab4TaskId && !tab4Loading && !tab4Error && tab4Data && (() => {
                const appliedG1 = tab4AppliedPair?.g1 ?? tab4G1;
                const appliedG2 = tab4AppliedPair?.g2 ?? tab4G2;
                const filteredTab4Data = filterAndSortRows(tab4Data, tab4Search, tab4Sort);
                const tab4Cols = tab4Data.length > 0
                  ? (() => {
                      const allKeys = Array.from(new Set(tab4Data.flatMap(row => Object.keys(row))));
                      const pref = ["gene_id", "avg_log2FC", "p_val", "p_val_adj", "pct.1", "pct.2"];
                      const ordered = pref.filter(k => allKeys.includes(k));
                      const rest = allKeys.filter(k => !pref.includes(k));
                      return [...ordered, ...rest];
                    })()
                  : [];
                return (
                <div className="animate-fade-in">
                  <div className="flex gap-4 text-xs mb-3" style={{ color: "var(--clr-text-faint)" }}>
                    <span>分析对：<strong style={{ color: "var(--clr-text)" }}>{appliedG1.join('+')} vs {appliedG2.join('+')}</strong></span>
                  </div>
                  {/* 火山图 */}
                  {tab4Volcano && tab4Volcano.length > 0 && (
                    <div className="mb-4">
                      <VolcanoPlot
                        data={tab4Volcano}
                        title={`${appliedG1.join('+')} vs ${appliedG2.join('+')}`}
                        height={550}
                        plotFormat={(task.params?.plot_format as string) || "png"}
                        projectName={projectName}
                        completedAt={tab4Task?.completed_at}
                      />
                    </div>
                  )}
                  <div className="space-y-2 mb-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="card-label">
                        分组差异基因预览
                        <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>
                          — {tab4Search.trim() ? `匹配 ${filteredTab4Data.length} / ${tab4Data.length} 行` : `显示前 ${tab4Data.length} 行`}
                        </span>
                      </div>
                      <div className="flex items-center gap-1.5">
                        <input
                          type="text"
                          value={tab4Search}
                          onChange={(e) => setTab4Search(e.target.value)}
                          placeholder="搜索基因名 / Gene ID..."
                          className="text-xs px-2.5 py-1 rounded border bg-white focus:outline-none"
                          style={{ borderColor: "var(--clr-border)", color: "var(--clr-text)", width: 200 }}
                        />
                        {tab4Search && (
                          <button
                            type="button"
                            onClick={() => setTab4Search("")}
                            className="text-xs px-2 py-1 rounded hover:bg-stone-100"
                            style={{ color: "var(--clr-text-muted)" }}
                            title="清除筛选"
                          >
                            ✕
                          </button>
                        )}
                      </div>
                    </div>
                    <div className="table-wrap" style={{ maxWidth: "100%", overflowX: "auto" }}>
                      <table style={{ fontSize: "0.7rem" }}>
                        <thead>
                          <tr>
                            {tab4Cols.map((c) => {
                              const active = tab4Sort?.key === c;
                              return (
                                <th
                                  key={c}
                                  onClick={() => setTab4Sort((prev) => toggleSort(prev, c))}
                                  style={{ whiteSpace: "nowrap", cursor: "pointer", userSelect: "none" }}
                                  title="点击按此列排序"
                                >
                                  {c.toUpperCase()}
                                  <span className="ml-1 opacity-70">
                                    {active ? (tab4Sort?.dir === "asc" ? "↑" : "↓") : "↕"}
                                  </span>
                                </th>
                              );
                            })}
                          </tr>
                        </thead>
                        <tbody>
                          {filteredTab4Data.length > 0 ? (
                            filteredTab4Data.map((row, i) => (
                              <tr key={i}>
                                {tab4Cols.map((c) => (
                                  <td
                                    key={c}
                                    style={{
                                      whiteSpace: "nowrap",
                                      maxWidth: "180px",
                                      overflow: "hidden",
                                      textOverflow: "ellipsis",
                                      ...(c === "gene_id" ? { fontFamily: "var(--font-mono)", color: "var(--clr-amber-dark)" } : {}),
                                    }}
                                  >
                                    {fmtCell(row[c])}
                                  </td>
                                ))}
                              </tr>
                            ))
                          ) : (
                            <tr>
                              <td colSpan={Math.max(1, tab4Cols.length)} className="text-center py-4" style={{ color: "var(--clr-text-faint)" }}>
                                未找到匹配的差异基因
                              </td>
                            </tr>
                          )}
                        </tbody>
                      </table>
                    </div>
                  </div>
                  {(() => {
                    const fmt4 = (task.params?.plot_format as string) || "png";
                    const ts = tab4Task?.completed_at ? tab4Task.completed_at.replace(/[-:T]/g, '').slice(0, 14) : "";
                    const g1Label = appliedG1.join('_');
                    const g2Label = appliedG2.join('_');
                    // 使用 task result_path 中的实际文件名（而非硬编码名）
                    const actualCsvName = tab4Task?.result_path
                      ? tab4Task.result_path.split('/').pop()!
                      : `markers_pairwise_${g1Label}_vs_${g2Label}.csv`;
                    const downloadCsvName = actualCsvName.replace(
                      /_markers_pairwise_(\d{14})_/,
                      "_markers_$1_pairwise_"
                    );

                    return (
                      <AuthDownloadLink 
                        url={`/api/tasks/${tab4TaskId}/plot?name=${encodeURIComponent(actualCsvName)}`} 
                        filename={downloadCsvName}
                        className="inline-flex items-center gap-2 px-3 py-1.5 text-xs font-medium rounded transition-colors text-white hover:opacity-90"
                        style={{ background: "var(--clr-amber)", boxShadow: "0 2px 4px rgba(200,96,25,0.2)" }}
                      >
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                        下载分组差异基因表 (.csv)
                      </AuthDownloadLink>
                    );
                  })()}
                </div>);
              })()}
          </div>
        )}

      </div>
    </div>
  );
}

/** 富集分析结果 — 严格依赖 R 原版脚本输出，展示 ggplot2 图 */
function EnrichResult({ data, taskId }: { data: Record<string, unknown> | null; taskId?: string }) {
  const enrichData = data?.enrich_data as EnrichData | undefined;
  const stats      = data?.stats as { pathway?: string; direction?: string; significant_terms?: number } | undefined;

  // 安全提取 plot_path：R jsonlite 有时将单元素向量序列化为 ["path"] 数组
  const plotPath    = safeString(data?.plot_path);
  const plotFileName = plotPath ? plotPath.split("/").pop() : null;
  const plotSrc = plotFileName && taskId
    ? `/api/tasks/${taskId}/plot?name=${encodeURIComponent(plotFileName)}`
    : null;

  const directCsvPath = safeString(data?.csv_path);
  const rawResultPath = safeString(data?.result_path);
  const resultCsvName = rawResultPath && /\.csv$/i.test(rawResultPath) ? rawResultPath.split("/").pop() : null;
  const csvFileName =
    (directCsvPath ? directCsvPath.split("/").pop() : null) ||
    resultCsvName ||
    (plotFileName
      ? plotFileName.replace("plot_enrich_", "enrich_").replace(/\.(png|pdf|svg|tiff?)$/i, ".csv")
      : null);
  const csvSrc = csvFileName && taskId
    ? `/api/tasks/${taskId}/plot?name=${encodeURIComponent(csvFileName)}`
    : null;

  return (
    <div className="space-y-4">
      {/* 摘要 stats */}
      {stats && (
        <div className="flex flex-wrap gap-3 text-xs" style={{ color: "var(--clr-text-faint)" }}>
          <span>通路数据库：<strong style={{ color: "var(--clr-amber)" }}>{stats.pathway}</strong></span>
          {typeof stats.direction === "string" && <span>基因方向：<strong style={{ color: "var(--clr-text)" }}>{stats.direction}</strong></span>}
          <span>显著通路：<strong style={{ color: stats.significant_terms ? "var(--clr-amber)" : "var(--clr-text-faint)" }}>
            {stats.significant_terms ?? 0} 条
          </strong></span>
        </div>
      )}

      {/* R 原版 ggplot2 图（主展示） */}
      {plotSrc ? (
        <div className="space-y-2">
          <p className="text-xs font-medium" style={{ color: "var(--clr-amber-dark)" }}>
            富集分析图
            <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>
              — R ggplot2 原版输出（{stats?.pathway} {stats?.direction}）
            </span>
          </p>
          <div className="relative w-full">
            <AuthImg
              src={plotSrc}
              alt={`${stats?.pathway} ${stats?.direction} enrichment plot`}
              className="w-full rounded border"
              style={{ border: "1px solid var(--clr-border)", background: "#fff" }}
            />
            <div className="absolute bottom-3 right-3 flex gap-2">
              {csvSrc && (
                <AuthDownloadLink
                  url={csvSrc}
                  filename={csvFileName ?? "enrich_result.csv"}
                  className="inline-flex items-center justify-center gap-1.5 h-9 px-3 rounded-lg text-xs font-medium transition-all hover:scale-105"
                  style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber-dark)" }}
                  title="下载表格数据 (CSV)"
                >
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg>
                </AuthDownloadLink>
              )}
              <AuthDownloadLink
                url={plotSrc}
                filename={plotFileName ?? "enrich_plot.png"}
                className="inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-105"
                style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
                title="下载图片"
              >
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              </AuthDownloadLink>
            </div>
          </div>
        </div>
      ) : enrichData ? (
        /* PNG 不可用时 fallback 到 Plotly 气泡图 */
        <div>
          <p className="text-xs mb-2 font-medium" style={{ color: "var(--clr-amber-dark)" }}>
            富集气泡图
            <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>
              — {enrichData.terms.length} 个通路
            </span>
          </p>
          <EnrichBubble data={enrichData} title={`${stats?.pathway ?? "GO"} Enrichment (${stats?.direction ?? ""})`} />
        </div>
      ) : (
        <div className="callout text-xs">
          富集数据暂未返回（可能无显著通路，或需重新运行富集步骤以生成新格式数据）
        </div>
      )}
    </div>
  );
}


/** Marker 基因表达结果组件 (Step 7) */
/**
 * R/jsonlite 标量安全提取 —— plumber 默认将标量序列化为单元素数组
 * 例如 ["plot"] → "plot"，同时保留真正的数组。
 */
function unboxScalar<T>(v: unknown): T {
  return (Array.isArray(v) && v.length === 1 ? v[0] : v) as T;
}

function MarkerExprResult({ data, taskId, task }: { data: Record<string, unknown> | null; taskId?: string; task: Task }) {
  const phase     = unboxScalar<string | undefined>(data?.phase);
  const cellType  = unboxScalar<string | undefined>(data?.cell_type);
  const cellTypes = data?.cell_types as string[] | undefined;
  const markerTable = data?.marker_table as Array<{ CellType: string; Markers: string }> | undefined;
  const plotPath  = unboxScalar<string | undefined>(data?.plot_path);
  const archiveName = unboxScalar<string | undefined>(data?.archive_name);
  const nMarkers  = unboxScalar<number | undefined>(data?.n_markers);

  // Phase B 子 Tab 状态
  const [activeTab, setActiveTab] = useState<"plot" | "table">("plot");

  // 表格分页
  const ITEMS_PER_PAGE = 8;
  const [tablePage, setTablePage] = useState(0);
  const totalPages = markerTable ? Math.ceil(markerTable.length / ITEMS_PER_PAGE) : 0;
  const pagedRows  = markerTable
    ? markerTable.slice(tablePage * ITEMS_PER_PAGE, (tablePage + 1) * ITEMS_PER_PAGE)
    : [];

  // 图片 URL
  const plotFileName = plotPath ? plotPath.split("/").pop() : null;
  const plotSrc = plotFileName && taskId
    ? `/api/tasks/${taskId}/plot?name=${encodeURIComponent(plotFileName)}`
    : null;

  if (!data) {
    return <div className="callout text-xs">无结果数据</div>;
  }

  /* ── 通用表格渲染 ── */
  const renderTable = () => (
    markerTable && markerTable.length > 0 ? (
      <div>
        <p className="text-xs font-medium mb-2" style={{ color: "var(--clr-amber-dark)" }}>
          Marker 基因列表
          <span className="font-normal ml-1" style={{ color: "var(--clr-text-faint)" }}>
            — 共 {markerTable.length} 种细胞类型
          </span>
        </p>
        <div style={{ overflowX: "auto" }}>
          <table style={{ width: "100%", fontSize: "12px", borderCollapse: "collapse" }}>
            <thead>
              <tr>
                <th style={{ textAlign: "left", padding: "6px 8px", background: "var(--clr-bg)", borderBottom: "1px solid var(--clr-border)", fontWeight: 600, color: "var(--clr-text-muted)" }}>
                  CellType
                </th>
                <th style={{ textAlign: "left", padding: "6px 8px", background: "var(--clr-bg)", borderBottom: "1px solid var(--clr-border)", fontWeight: 600, color: "var(--clr-text-muted)" }}>
                  Markers
                </th>
              </tr>
            </thead>
            <tbody>
              {pagedRows.map((row, i) => (
                <tr key={i} style={{ borderBottom: "1px solid var(--clr-border)" }}>
                  <td style={{ padding: "5px 8px", fontWeight: 500, color: "var(--clr-text)", whiteSpace: "nowrap" }}>
                    {row.CellType}
                  </td>
                  <td style={{ padding: "5px 8px", color: "var(--clr-text-faint)", wordBreak: "break-word" }}>
                    {row.Markers}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {totalPages > 1 && (
          <div className="flex items-center justify-between mt-2" style={{ fontSize: "11px", color: "var(--clr-text-faint)" }}>
            <span>第 {tablePage + 1} / {totalPages} 页</span>
            <div className="flex gap-2">
              <button
                disabled={tablePage === 0}
                onClick={() => setTablePage(p => p - 1)}
                className="px-2 py-0.5 rounded"
                style={{ border: "1px solid var(--clr-border)", opacity: tablePage === 0 ? 0.4 : 1 }}
              >
                上一页
              </button>
              <button
                disabled={tablePage >= totalPages - 1}
                onClick={() => setTablePage(p => p + 1)}
                className="px-2 py-0.5 rounded"
                style={{ border: "1px solid var(--clr-border)", opacity: tablePage >= totalPages - 1 ? 0.4 : 1 }}
              >
                下一页
              </button>
            </div>
          </div>
        )}
      </div>
    ) : null
  );

  return (
    <div className="space-y-4">
      {/* Phase A: 解析完成 — 直接显示表格 */}
      {phase === "parse" && (
        <>
          <div className="callout text-xs" style={{
            background: "rgba(22,163,74,0.05)",
            border: "1px solid rgba(22,163,74,0.15)",
          }}>
            <p style={{ color: "#15803d" }}>
              Marker 文件解析完成：共 <strong>{cellTypes?.length || 0}</strong> 种细胞类型。
              请在左侧选择细胞类型后点击「执行 Marker 表达」生成图片。
            </p>
          </div>
          {renderTable()}
        </>
      )}

      {/* Phase B: 绘图完成 — Tab 切换 */}
      {phase === "plot" && (
        <>
          {/* 状态提示 */}
          {cellType && (
            <div className="callout text-xs" style={{
              background: "rgba(22,163,74,0.05)",
              border: "1px solid rgba(22,163,74,0.15)",
            }}>
              <p style={{ color: "#15803d" }}>
                当前细胞类型: <strong>{cellType}</strong>，
                匹配到 <strong>{nMarkers}</strong> 个有效 Marker 基因
              </p>
            </div>
          )}

          {/* Tab 导航 */}
          <div className="flex gap-2">
            {([
              { id: "plot" as const, label: "表达图" },
              { id: "table" as const, label: "Marker 列表" },
            ]).map(t => (
              <button
                key={t.id}
                onClick={() => setActiveTab(t.id)}
                className="px-3 py-1.5 rounded text-xs font-medium transition-all"
                style={activeTab === t.id
                  ? { background: "var(--clr-amber)", color: "#fff", boxShadow: "0 0 8px rgba(200,96,25,0.4)" }
                  : { background: "transparent", color: "var(--clr-text-muted)", border: "1px solid var(--clr-border)" }
                }
              >{t.label}</button>
            ))}
          </div>

          {/* Tab 内容 */}
          {activeTab === "plot" && plotSrc && taskId && (
            <div style={{
              position: "relative",
              maxWidth: (nMarkers ?? 4) <= 1 ? "50%" : (nMarkers ?? 4) <= 2 ? "65%" : (nMarkers ?? 4) <= 3 ? "80%" : "100%",
            }}>
              <p className="text-xs font-medium mb-2" style={{ color: "var(--clr-amber-dark)" }}>
                {cellType} — FeaturePlot + VlnPlot
              </p>
              <AuthImg
                src={plotSrc}
                alt={`Marker expression: ${cellType}`}
                style={{ width: "100%", borderRadius: 8, border: "1px solid var(--clr-border)" }}
              />
              {/* 下载按钮 */}
              <div style={{ position: "absolute", bottom: 8, right: 8, display: "flex", gap: 4 }}>
                <AuthDownloadLink
                  url={`/api/tasks/${taskId}/plot?name=${encodeURIComponent(plotFileName!)}`}
                  filename={archiveName ? archiveName.split('/').pop()! : (plotFileName || `marker_expr_${cellType}.png`)}
                  className="inline-flex items-center justify-center w-9 h-9 rounded-lg transition-all hover:scale-110"
                  style={{ background: "rgba(255,255,255,0.92)", boxShadow: "0 2px 8px rgba(0,0,0,0.10)", color: "var(--clr-amber)" }}
                >
                  <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                </AuthDownloadLink>
              </div>
            </div>
          )}

          {activeTab === "table" && renderTable()}
        </>
      )}
    </div>
  );
}


/* ===================================================
   通用步骤结果组件（Monocle / CellChat / inferCNV）
=================================================== */

/** WGCNA 结果组件 */
function WGCNAResult({ data, taskId }: { data: Record<string, unknown> | null; taskId?: string }) {
  const [activeTab, setActiveTab] = React.useState<"plots" | "data">("plots");
  if (!data) {
    return (
      <div className="text-center py-8" style={{ color: "var(--clr-text-faint)" }}>
        <p className="text-xs">结果数据为空</p>
      </div>
    );
  }

  const rawPlotPaths = data.plot_paths as Record<string, unknown> | undefined;
  const rawDataPaths = data.data_paths as Record<string, unknown> | undefined;
  type WGCNAStats = {
    cell_type?: string;
    soft_power: number;
    n_modules: number;
    n_hub_genes: number;
    harmonized?: boolean | boolean[];
  };
  const stats = data.stats as WGCNAStats | Record<string, WGCNAStats> | undefined;

  const plotPaths: Record<string, string> | undefined = rawPlotPaths
    ? Object.fromEntries(
        Object.entries(rawPlotPaths)
          .map(([k, v]) => [k, Array.isArray(v) ? String(v[0]) : String(v ?? '')] as [string, string])
          .filter(([, v]) => Boolean(v))
      )
    : undefined;
  const dataPaths: Record<string, string> | undefined = rawDataPaths
    ? Object.fromEntries(
        Object.entries(rawDataPaths)
          .map(([k, v]) => [k, Array.isArray(v) ? String(v[0]) : String(v ?? '')] as [string, string])
          .filter(([, v]) => Boolean(v))
      )
    : undefined;

  const getFileName = (path: string) => path.split('/').pop() || path;
  const getDownloadUrl = (filePath: string) => {
    const fileName = getFileName(filePath);
    return `/api/tasks/${taskId}/plot?name=${encodeURIComponent(fileName)}`;
  };

  // 图表友好名称映射
  const formatPlotLabel = (filename: string) => {
    const labels: Record<string, string> = {
      'SoftPower': '软阈值选择',
      'Dendrogram': '模块树状图',
      'modules_kME': '模块 kME 排名',
      'modules_MEs': '模块特征图',
      'modules_MEs_DotPlot': '模块表达点图',
      'modules_hMEs': '模块特征图',
      'modules_hMEs_DotPlot': '模块表达点图',
      'modules_cor': '模块相关性热图',
    };
    // 从 make_output_name 格式提取: proj_wgcna_时间戳_CellType_PlotType.ext
    // 或旧格式: CellType_PlotType.ext
    const nameOnly = filename.replace(/\.[^.]+$/, '');
    for (const [key, label] of Object.entries(labels)) {
      if (nameOnly.endsWith("_" + key)) {
        // 提取 key 之前的部分作为细胞类型（跳过 proj_wgcna_ 时间戳前缀）
        const beforeKey = nameOnly.slice(0, -key.length - 1);
        // 去掉 proj_wgcna_YYYYMMDDHHMMSS_ 前缀，保留细胞类型
        const ct = beforeKey.replace(/^.*?_wgcna_\d{14}_/, '');
        return ct ? ct + ' — ' + label : label;
      }
    }
    // Fallback: 去掉所有前缀，保留可读名称
    const cleaned = nameOnly.replace(/^.*?_wgcna_\d{14}_/, '').replace(/_/g, ' ');
    return cleaned || nameOnly.replace(/_/g, ' ');
  };

  const plotEntries = plotPaths ? Object.entries(plotPaths) : [];
  const dataEntries = dataPaths ? Object.entries(dataPaths) : [];

  const failures = Object.entries(data.failures ?? {});

  // 兼容旧任务的扁平统计和当前按细胞类型分组的统计。
  const statEntries: (WGCNAStats & { ct: string })[] = !stats ? []
    : typeof stats.n_modules === "number"
      ? [{ ...(stats as WGCNAStats), ct: String(stats.cell_type || "—") }]
      : Object.entries(stats as Record<string, WGCNAStats>).map(([ct, values]) => ({ ...values, ct }));

  return (
    <div className="space-y-4">
      {failures.length > 0 && (
        <div role="status" className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
          <strong>WGCNA 部分完成，以下细胞类型分析失败</strong>
          {failures.map(([ct, message]) => <p key={ct}>{ct} · {String(message)}</p>)}
        </div>
      )}
      {/* 统计摘要卡片 — 每个细胞类型一组 */}
      {statEntries.map((s) => (
        <div key={s.ct}>
          <div className="text-xs font-bold mb-2 px-1" style={{ color: 'var(--clr-amber-dark)' }}>{s.ct}</div>
          <div className="grid grid-cols-3 gap-2">
            {[
              { label: '软阈值', value: s.soft_power },
              { label: '基因模块数', value: s.n_modules },
              { label: 'Hub 基因数', value: s.n_hub_genes },
            ].map((item) => (
              <div key={item.label} className="px-3 py-2 rounded-lg border" style={{ borderColor: 'var(--clr-border)', background: 'var(--clr-bg-alt)' }}>
                <div className="text-[11px] font-medium mb-0.5" style={{ color: 'var(--clr-text-faint)' }}>{item.label}</div>
                <div className="text-sm font-bold" style={{ color: 'var(--clr-amber-dark)' }}>{item.value}</div>
              </div>
            ))}
          </div>
          {(Array.isArray(s.harmonized) ? s.harmonized[0] : s.harmonized) === false && (
            <p className="mt-2 text-sm" style={{ color: 'var(--clr-text-muted)' }}>
              样本数不足 2 个，已使用未经 Harmony 校正的模块特征值（MEs）。
            </p>
          )}
          {Number(s.n_modules) === 1 && (
            <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
              {s.ct} 仅识别出 1 个有效模块，已完成评分。模块间相关性分析至少需要 2 个模块，因此未生成相关性热图。
            </p>
          )}
        </div>
      ))}
      {statEntries.length > 1 && <div className="border-t" style={{ borderColor: 'var(--clr-border)' }} />}

      {/* Tab 切换 */}
      <div className="flex gap-1 p-0.5 rounded" style={{ background: 'var(--clr-bg-alt)' }}>
        {(['plots', 'data'] as const).map(tab => (
          <button
            key={tab}
            onClick={() => setActiveTab(tab)}
            className="flex-1 px-3 py-1.5 rounded text-xs font-medium transition-all"
            style={activeTab === tab
              ? { background: 'var(--clr-bg-card)', color: 'var(--clr-amber-dark)', fontWeight: 600, boxShadow: '0 1px 3px rgba(0,0,0,0.06)' }
              : { color: 'var(--clr-text-muted)', cursor: 'pointer' }
            }
          >
            {tab === 'plots' ? `图表 (${plotEntries.length})` : `数据文件 (${dataEntries.length})`}
          </button>
        ))}
      </div>

      {/* 图表 Tab */}
      {activeTab === 'plots' && plotEntries.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {plotEntries.map(([name, path]) => (
            <div key={name} className="rounded-lg border overflow-hidden bg-white" style={{ borderColor: 'var(--clr-border)' }}>
              <div className="px-3 py-2 flex items-center justify-between" style={{ background: 'var(--clr-bg-alt)', borderBottom: '1px solid var(--clr-border)' }}>
                <span className="text-xs font-semibold" style={{ color: 'var(--clr-text)' }}>{formatPlotLabel(name)}</span>
                <AuthDownloadLink
                  url={getDownloadUrl(path)}
                  filename={getFileName(path)}
                  className="inline-flex items-center justify-center w-7 h-7 rounded transition-all hover:scale-110"
                  style={{ color: 'var(--clr-amber)' }}
                >
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                </AuthDownloadLink>
              </div>
              <AuthImg
                src={getDownloadUrl(path)}
                alt={name}
                className="w-full h-auto"
                style={{ maxHeight: 450, objectFit: 'contain', background: 'white' }}
              />
            </div>
          ))}
        </div>
      )}

      {activeTab === 'plots' && plotEntries.length === 0 && (
        <div className="text-center py-8" style={{ color: 'var(--clr-text-faint)' }}>
          <p className="text-xs">暂无图表输出</p>
          <p className="text-[11px] mt-1">请确认 WGCNA 分析是否成功完成</p>
        </div>
      )}

      {/* 数据文件 Tab */}
      {activeTab === 'data' && dataEntries.length > 0 && (
        <div className="space-y-2">
          {dataEntries.map(([name, path]) => (
            <div key={name} className="flex items-center justify-between px-3 py-2.5 rounded-lg border" style={{ borderColor: 'var(--clr-border)', background: 'var(--clr-bg-alt)' }}>
              <div className="flex items-center gap-2 min-w-0">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" style={{ color: 'var(--clr-text-faint)', flexShrink: 0 }}><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
                <span className="text-xs truncate" style={{ color: 'var(--clr-text)' }}>{getFileName(name).replace(/^.*?_wgcna_\d{14}_/, '')}</span>
                <span className="text-[11px] shrink-0" style={{ color: 'var(--clr-text-faint)' }}>{name.endsWith('.rds') ? 'RDS' : name.endsWith('.csv') ? 'CSV' : ''}</span>
              </div>
              <AuthDownloadLink
                url={getDownloadUrl(path)}
                filename={getFileName(path)}
                className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-medium transition-all hover:scale-105 shrink-0"
                style={{ color: 'var(--clr-amber)', border: '1px solid var(--clr-border)' }}
              >
                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                下载
              </AuthDownloadLink>
            </div>
          ))}
        </div>
      )}

      {activeTab === 'data' && dataEntries.length === 0 && (
        <div className="text-center py-8" style={{ color: 'var(--clr-text-faint)' }}>
          <p className="text-xs">暂无数据文件</p>
        </div>
      )}
    </div>
  );
}

function GenericStepResult({ data, stepId, taskId, task }: { data: Record<string, unknown> | null; stepId: string; taskId?: string; task?: Task }) {
  if (!data) {
    return (
      <div className="text-center py-8" style={{ color: "var(--clr-text-faint)" }}>
        <p className="text-xs">结果数据为空</p>
      </div>
    );
  }

  // R jsonlite 将单值包装为数组，需要解包
  const unwrap = (val: unknown): unknown => Array.isArray(val) && val.length === 1 ? val[0] : val;
  const unwrapStr = (val: unknown): string | undefined => {
    const v = unwrap(val);
    return typeof v === "string" ? v : undefined;
  };
  const unwrapNum = (val: unknown): number | undefined => {
    const v = unwrap(val);
    return typeof v === "number" ? v : undefined;
  };

  const stats = data.stats as Record<string, unknown> | undefined;
  const rawPlotPaths = data.plot_paths as Record<string, unknown> | undefined;
  const rawDataPaths = data.data_paths as Record<string, unknown> | undefined;
  // 解包每个值（R jsonlite 可能将字符串包装为单元素数组）
  const plotPaths: Record<string, string> | undefined = rawPlotPaths
    ? Object.fromEntries(
        Object.entries(rawPlotPaths)
          .map(([k, v]) => [k, unwrapStr(v)] as [string, string | undefined])
          .filter((entry): entry is [string, string] => Boolean(entry[1]))
      )
    : undefined;
  const dataPaths: Record<string, string> | undefined = rawDataPaths
    ? Object.fromEntries(
        Object.entries(rawDataPaths)
          .map(([k, v]) => [k, unwrapStr(v)] as [string, string | undefined])
          .filter((entry): entry is [string, string] => Boolean(entry[1]))
      )
    : undefined;
  const outdir = unwrapStr(data.outdir);

  const stepLabels: Record<string, string> = {
    wgcna: "WGCNA 分析",
    monocle: "拟时序分析",
    cellchat: "细胞通讯分析",
    infercnv: "拷贝数变异分析",
    scenic: "转录因子调控分析",
  };

  const [activeTab, setActiveTab] = useState<"plots" | "data">("plots");

  // ── CellChat 信号通路下拉：复用 cellchat_obj.rds 按需重出 4 张通路特异图 ──
  const pathways: string[] = Array.isArray(data.pathways)
    ? (data.pathways as unknown[]).map(v => (Array.isArray(v) ? v[0] : v)).map(String).filter(Boolean)
    : [];
  // 通路特异图的 key：只在下拉面板里展示，不在下方主网格重复出现
  const isPwSpecificKey = (k: string) => /^(pathway_heatmap|pathway_contribution|gene_vln|gene_dot)(_\d+)?$/.test(k);
  // 首个通路的图不带编号后缀；带后缀的 _2、_3... 属于其它通路
  const isBasePwKey = (k: string) => /^(pathway_heatmap|pathway_contribution|gene_vln|gene_dot)$/.test(k);
  const pickPwPlots = (paths: Record<string, unknown>) => Object.fromEntries(
    Object.entries(paths)
      .filter(([k]) => isBasePwKey(k))
      .map(([k, v]) => [k, unwrapStr(v)])
      .filter(([, v]) => !!v)
  ) as Record<string, string>;
  // run 已生成的默认通路(=pathways[0])那套通路特异图，作为下拉面板的初始内容
  const initialPwPlots = (plotPaths
    ? pickPwPlots(plotPaths)
    : {});
  const hasInitialPw = Object.keys(initialPwPlots).length > 0;
  const [pwSel, setPwSel] = useState<string>(pathways[0] ?? "");
  const [pwLoading, setPwLoading] = useState(false);
  const [pwError, setPwError] = useState<string | null>(null);
  const [pwTaskId, setPwTaskId] = useState<string | null>(hasInitialPw ? (taskId ?? null) : null);
  const [pwName, setPwName] = useState<string>(hasInitialPw ? (pathways[0] ?? "") : "");
  const [pwPlots, setPwPlots] = useState<Record<string, string> | null>(hasInitialPw ? initialPwPlots : null);
  const scenicData = data.scenic_data as Record<string, unknown> | undefined;
  const rawRegulons = scenicData?.regulons ?? data.regulons ?? data.top_regulons;
  const regulonOptions: string[] = Array.from(new Set(
    (Array.isArray(rawRegulons) ? rawRegulons : rawRegulons ? [rawRegulons] : [])
      .map(v => (Array.isArray(v) ? v[0] : v))
      .map(String)
      .filter(Boolean)
  ));
  const [scenicRegSel, setScenicRegSel] = useState<string>(regulonOptions[0] ?? "");
  const [scenicLoading, setScenicLoading] = useState(false);
  const [scenicError, setScenicError] = useState<string | null>(null);
  const [scenicPlots, setScenicPlots] = useState<Record<string, string> | null>(null);
  const [scenicHeatSel, setScenicHeatSel] = useState<string[]>(regulonOptions.slice(0, 5));
  const [scenicHeatOpen, setScenicHeatOpen] = useState(false);
  const [scenicHeatLoading, setScenicHeatLoading] = useState(false);
  const [scenicHeatError, setScenicHeatError] = useState<string | null>(null);
  const scenicRequestRef = useRef<AbortController | null>(null);
  useEffect(() => () => scenicRequestRef.current?.abort(), []);
  const effectivePlotPaths = plotPaths
    ? {
        ...plotPaths,
        ...(stepId === "scenic" ? (scenicPlots || {}) : {}),
      }
    : undefined;
  // cellchat 主网格排除通路特异图（避免与上方下拉面板重复）；其它步骤不变
  const mainPlotEntries = effectivePlotPaths
    ? Object.entries(effectivePlotPaths).filter(([k]) => !(stepId === "cellchat" && pathways.length > 0 && isPwSpecificKey(k)))
    : [];

  const runPathway = async () => {
    if (!pwSel || !task) return;
    setPwLoading(true); setPwError(null);
    try {
      const res = await authedFetch("/api/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          project_id: task.project_id,
          step: "cellchat_pathway",
          params: { ...(task.params || {}), pathway: pwSel, cellchat_obj: dataPaths?.cellchat_obj },
        }),
      });
      const t = await res.json();
      if (!res.ok) {
        const d = (t as { detail?: unknown })?.detail;
        const msg = typeof d === "string" ? d
          : Array.isArray(d) ? d.map((x) => (x && typeof x === "object" && "msg" in x ? (x as { msg: string }).msg : JSON.stringify(x))).join("; ")
          : d ? JSON.stringify(d) : "提交失败";
        throw new Error(msg);
      }
      const poll = async (id: string): Promise<Record<string, unknown>> => {
        const r = await authedFetch(`/api/tasks/${id}`);
        const fresh = await r.json();
        if (fresh.status === "failed") throw new Error(fresh.error_msg || "任务失败");
        if (fresh.status === "completed") return fresh;
        await new Promise(rs => setTimeout(rs, 2000));
        return poll(id);
      };
      await poll(t.id);
      const rRes = await authedFetch(`/api/tasks/${t.id}/result`);
      const final = await rRes.json();
      const rawpp = final.plot_paths as Record<string, unknown> | undefined;
      const pp = rawpp ? pickPwPlots(rawpp) : {};
      setPwTaskId(t.id);
      setPwName(pwSel);
      setPwPlots(pp as Record<string, string>);
    } catch (e) {
      setPwError(e instanceof Error ? e.message : String(e));
    } finally {
      setPwLoading(false);
    }
  };

  const runScenicRegulon = async (regulon: string) => {
    if (!regulon || !task) return;
    scenicRequestRef.current?.abort();
    const controller = new AbortController();
    scenicRequestRef.current = controller;
    setScenicLoading(true);
    setScenicError(null);
    try {
      const res = await authedFetch("/api/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({
          project_id: task.project_id,
          step: "scenic_regulon",
          params: { ...(task.params || {}), regulon },
        }),
      });
      const t = await res.json();
      if (!res.ok) {
        const d = (t as { detail?: unknown })?.detail;
        const msg = typeof d === "string" ? d
          : Array.isArray(d) ? d.map((x) => (x && typeof x === "object" && "msg" in x ? (x as { msg: string }).msg : JSON.stringify(x))).join("; ")
          : d ? JSON.stringify(d) : "提交失败";
        throw new Error(msg);
      }
      const poll = async (id: string): Promise<Record<string, unknown>> => {
        if (controller.signal.aborted) throw new DOMException("Aborted", "AbortError");
        const r = await authedFetch(`/api/tasks/${id}`, { signal: controller.signal });
        const fresh = await r.json();
        if (fresh.status === "failed") throw new Error(fresh.error_msg || "任务失败");
        if (fresh.status === "completed") return fresh;
        await new Promise<void>((resolve, reject) => {
          const timer = setTimeout(resolve, 1500);
          controller.signal.addEventListener("abort", () => {
            clearTimeout(timer);
            reject(new DOMException("Aborted", "AbortError"));
          }, { once: true });
        });
        return poll(id);
      };
      await poll(t.id);
      const rRes = await authedFetch(`/api/tasks/${t.id}/result`, { signal: controller.signal });
      const final = await rRes.json();
      if (!rRes.ok) throw new Error(final?.detail ? String(final.detail) : "结果读取失败");
      const rawpp = final.plot_paths as Record<string, unknown> | undefined;
      const pp = rawpp
        ? Object.fromEntries(Object.entries(rawpp).map(([k, v]) => [k, unwrapStr(v)]).filter(([, v]) => !!v))
        : {};
      if (Object.keys(pp).length === 0) throw new Error("未生成 regulon 图表");
      setScenicPlots(prev => ({ ...(prev || {}), ...(pp as Record<string, string>) }));
    } catch (e) {
      if (!controller.signal.aborted) setScenicError(e instanceof Error ? e.message : String(e));
    } finally {
      if (!controller.signal.aborted) setScenicLoading(false);
    }
  };

  const runScenicHeatmap = async () => {
    if (scenicHeatSel.length === 0 || !task) return;
    scenicRequestRef.current?.abort();
    const controller = new AbortController();
    scenicRequestRef.current = controller;
    setScenicHeatLoading(true);
    setScenicHeatError(null);
    try {
      const res = await authedFetch("/api/tasks", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({
          project_id: task.project_id,
          step: "scenic_regulon",
          params: { ...(task.params || {}), regulons: scenicHeatSel },
        }),
      });
      const t = await res.json();
      if (!res.ok) {
        const d = (t as { detail?: unknown })?.detail;
        const msg = typeof d === "string" ? d
          : Array.isArray(d) ? d.map((x) => (x && typeof x === "object" && "msg" in x ? (x as { msg: string }).msg : JSON.stringify(x))).join("; ")
          : d ? JSON.stringify(d) : "提交失败";
        throw new Error(msg);
      }
      const poll = async (id: string): Promise<Record<string, unknown>> => {
        if (controller.signal.aborted) throw new DOMException("Aborted", "AbortError");
        const r = await authedFetch(`/api/tasks/${id}`, { signal: controller.signal });
        const fresh = await r.json();
        if (fresh.status === "failed") throw new Error(fresh.error_msg || "任务失败");
        if (fresh.status === "completed") return fresh;
        await new Promise<void>((resolve, reject) => {
          const timer = setTimeout(resolve, 1500);
          controller.signal.addEventListener("abort", () => {
            clearTimeout(timer);
            reject(new DOMException("Aborted", "AbortError"));
          }, { once: true });
        });
        return poll(id);
      };
      await poll(t.id);
      const rRes = await authedFetch(`/api/tasks/${t.id}/result`, { signal: controller.signal });
      const final = await rRes.json();
      if (!rRes.ok) throw new Error(final?.detail ? String(final.detail) : "结果读取失败");
      const rawpp = final.plot_paths as Record<string, unknown> | undefined;
      const pp = rawpp
        ? Object.fromEntries(Object.entries(rawpp).map(([k, v]) => [k, unwrapStr(v)]).filter(([, v]) => !!v))
        : {};
      if (!pp.regulon_heatmap) throw new Error("未生成 regulon 热图");
      setScenicPlots(prev => ({ ...(prev || {}), ...(pp as Record<string, string>) }));
      setScenicHeatOpen(false);
    } catch (e) {
      if (!controller.signal.aborted) setScenicHeatError(e instanceof Error ? e.message : String(e));
    } finally {
      if (!controller.signal.aborted) setScenicHeatLoading(false);
    }
  };

  // 提取文件名
  const getFileName = (path: string) => path.split("/").pop() || path;
  const formatPlotLabel = (name: string) => {
    if (stepId === "scenic" && (name === "regulon_umap" || name === "regulon_vln" || name === "regulon_violin") && scenicRegSel) {
      return `${name === "regulon_umap" ? "Regulon UMAP" : "Regulon 表达"} — ${scenicRegSel}`;
    }
    if (stepId === "scenic" && name === "regulon_heatmap") {
      return `Regulon 热图 — ${scenicHeatSel.length} 个`;
    }
    if (stepId === "scenic" && name === "regulon_bar") {
      return `Regulon 柱状图 — ${scenicHeatSel.length} 个`;
    }
    return name.replace(/_/g, " ");
  };
  const getDisplayFileName = (path: string) => {
    const fileName = getFileName(path);
    const extMatch = fileName.match(/\.[^.]+$/);
    if (!extMatch) return fileName;
    const ext = extMatch[0];
    const base = fileName.slice(0, -ext.length);
    const redundantSuffix = new RegExp(`_${ext.slice(1)}$`, "i");
    return redundantSuffix.test(base) ? `${base.replace(redundantSuffix, "")}${ext}` : fileName;
  };

  // 构建下载 URL
  const getDownloadUrl = (filePath: string) => {
    const fileName = getFileName(filePath);
    return `/api/tasks/${taskId}/plot?name=${encodeURIComponent(fileName)}`;
  };

  return (
    <div className="space-y-4">
      {/* 统计摘要 */}
      {stats && (
        <div className="flex flex-wrap gap-3">
          {Object.entries(stats).map(([key, val]) => {
            const v = unwrap(val);
            return (
              <div key={key} className="px-3 py-2 rounded border" style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-alt)" }}>
                <div className="text-[11px] font-medium" style={{ color: "var(--clr-text-faint)" }}>{key.replace(/_/g, " ")}</div>
                <div className="text-sm font-semibold" style={{ color: "var(--clr-text)" }}>{String(v)}</div>
              </div>
            );
          })}
        </div>
      )}

      {/* CellChat 信号通路下拉选择（仿差异基因按需出图） */}
      {stepId === "cellchat" && pathways.length > 0 && (
        <div className="rounded-lg border p-3 space-y-3" style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-alt)" }}>
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-xs font-semibold" style={{ color: "var(--clr-text)" }}>信号通路</span>
            <select
              value={pwSel}
              onChange={e => setPwSel(e.target.value)}
              className="text-xs px-2 py-1.5 rounded border"
              style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-card)", color: "var(--clr-text)", minWidth: 160 }}
            >
              {pathways.map(pw => <option key={pw} value={pw}>{pw}</option>)}
            </select>
            <button
              onClick={runPathway}
              disabled={pwLoading || !pwSel}
              className="text-xs px-3 py-1.5 rounded font-medium transition-all disabled:opacity-50"
              style={{ background: "var(--clr-amber)", color: "white", cursor: pwLoading ? "default" : "pointer" }}
            >
              {pwLoading ? "生成中…" : "展示该通路"}
            </button>
            <span className="text-[11px]" style={{ color: "var(--clr-text-faint)" }}>
              共 {pathways.length} 条通路
            </span>
          </div>
          {pwError && <div className="text-xs" style={{ color: "#D24B40" }}>出错：{pwError}</div>}
          {pwPlots && Object.keys(pwPlots).length > 0 && (
            <div>
              <div className="text-[11px] mb-2" style={{ color: "var(--clr-text-muted)" }}>当前通路：<b>{pwName}</b></div>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {Object.entries(pwPlots).map(([name, path]) => (
                  <div key={name} className="rounded-lg border overflow-hidden" style={{ borderColor: "var(--clr-border)" }}>
                    <div className="px-3 py-2 flex items-center justify-between" style={{ background: "var(--clr-bg-card)", borderBottom: "1px solid var(--clr-border)" }}>
                      <span className="text-xs font-medium" style={{ color: "var(--clr-text)" }}>{name.replace(/_/g, " ")}</span>
                      <AuthDownloadLink
                        url={`/api/tasks/${pwTaskId}/plot?name=${encodeURIComponent(getFileName(path))}`}
                        filename={getFileName(path)}
                        className="inline-flex items-center justify-center w-7 h-7 rounded transition-all hover:scale-110"
                        style={{ color: "var(--clr-amber)" }}
                      >
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                      </AuthDownloadLink>
                    </div>
                    <AuthImg
                      src={`/api/tasks/${pwTaskId}/plot?name=${encodeURIComponent(getFileName(path))}`}
                      alt={name}
                      className="w-full h-auto"
                      style={{ maxHeight: 400, objectFit: "contain", background: "white" }}
                    />
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {stepId === "scenic" && regulonOptions.length > 0 && (
        <div className="rounded-lg border p-3 space-y-2" style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-alt)" }}>
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-xs font-semibold" style={{ color: "var(--clr-text)" }}>感兴趣 Regulon</span>
            <select
              value={scenicRegSel}
              onChange={e => {
                const value = e.target.value;
                setScenicRegSel(value);
                void runScenicRegulon(value);
              }}
              disabled={scenicLoading}
              className="text-xs px-2 py-1.5 rounded border"
              style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-card)", color: "var(--clr-text)", minWidth: 220 }}
            >
              {regulonOptions.map(reg => <option key={reg} value={reg}>{reg}</option>)}
            </select>
            <span className="text-[10px]" style={{ color: "var(--clr-text-faint)" }}>
              {scenicLoading ? "图表生成中…" : `共 ${regulonOptions.length} 个`}
            </span>
          </div>
          {scenicError && <div className="text-xs" style={{ color: "#D24B40" }}>出错：{scenicError}</div>}
          <p className="text-[10px]" style={{ color: "var(--clr-text-faint)" }}>
            默认显示活性方差最高的 Regulon；切换后自动重绘 UMAP 和小提琴图。
          </p>
        </div>
      )}

      {stepId === "scenic" && regulonOptions.length > 0 && (
        <div className="rounded-lg border p-3 space-y-2" style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-alt)" }}>
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-xs font-semibold" style={{ color: "var(--clr-text)" }}>热图 Regulons</span>
            <div className="relative">
              <button
                type="button"
                onClick={() => setScenicHeatOpen(v => !v)}
                className="text-xs px-2 py-1.5 rounded border inline-flex items-center gap-2"
                style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-card)", color: "var(--clr-text)", minWidth: 220 }}
              >
                <span>已选 {scenicHeatSel.length} / {regulonOptions.length} 个</span>
                <span style={{ color: "var(--clr-text-faint)" }}>▾</span>
              </button>
              {scenicHeatOpen && (
                <div
                  className="absolute left-0 mt-1 rounded border shadow-lg p-2 space-y-1"
                  style={{ zIndex: 30, background: "var(--clr-bg-card)", borderColor: "var(--clr-border)", minWidth: 240, maxHeight: 280, overflowY: "auto" }}
                >
                  {regulonOptions.map(reg => (
                    <label key={reg} className="flex items-center gap-2 text-xs px-1 py-1 rounded cursor-pointer hover:bg-black/5" style={{ color: "var(--clr-text)" }}>
                      <input
                        type="checkbox"
                        checked={scenicHeatSel.includes(reg)}
                        onChange={e => {
                          setScenicHeatSel(prev => e.target.checked ? [...prev, reg] : prev.filter(x => x !== reg));
                        }}
                        className="accent-[#C86019]"
                      />
                      <span>{reg}</span>
                    </label>
                  ))}
                </div>
              )}
            </div>
            <button
              type="button"
              onClick={() => void runScenicHeatmap()}
              disabled={scenicHeatLoading || scenicHeatSel.length === 0}
              className="text-xs px-3 py-1.5 rounded font-medium transition-all disabled:opacity-50"
              style={{ background: "var(--clr-amber)", color: "white", cursor: scenicHeatLoading ? "default" : "pointer" }}
            >
              {scenicHeatLoading ? "生成中…" : "更新热图"}
            </button>
            <span className="text-[10px]" style={{ color: "var(--clr-text-faint)" }}>
              默认 top1–5
            </span>
          </div>
          {scenicHeatError && <div className="text-xs" style={{ color: "#D24B40" }}>出错：{scenicHeatError}</div>}
          <p className="text-[10px]" style={{ color: "var(--clr-text-faint)" }}>
            当前选择：{scenicHeatSel.length > 0 ? scenicHeatSel.join('、') : "未选择"}
          </p>
        </div>
      )}

      {/* Tab 切换 */}
      <div className="flex gap-1 p-0.5 rounded" style={{ background: "var(--clr-bg-alt)" }}>
        {(["plots", "data"] as const).map(tab => (
          <button
            key={tab}
            onClick={() => setActiveTab(tab)}
            className="flex-1 px-3 py-1.5 rounded text-xs transition-all"
            style={activeTab === tab
              ? { background: "var(--clr-bg-card)", color: "var(--clr-amber-dark)", fontWeight: 600, boxShadow: "0 1px 3px rgba(0,0,0,0.06)" }
              : { color: "var(--clr-text-muted)", cursor: "pointer" }
            }
          >
            {tab === "plots" ? "图表" : "数据文件"}
          </button>
        ))}
      </div>

      {/* 图表 Tab */}
      {activeTab === "plots" && mainPlotEntries.length > 0 && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {mainPlotEntries.map(([name, path]) => (
            <div key={name} className="rounded-lg border overflow-hidden" style={{ borderColor: "var(--clr-border)" }}>
              <div className="px-3 py-2 flex items-center justify-between" style={{ background: "var(--clr-bg-alt)", borderBottom: "1px solid var(--clr-border)" }}>
                <span className="text-xs font-medium" style={{ color: "var(--clr-text)" }}>{formatPlotLabel(name)}</span>
                <AuthDownloadLink
                  url={getDownloadUrl(path)}
                  filename={getFileName(path)}
                  className="inline-flex items-center justify-center w-7 h-7 rounded transition-all hover:scale-110"
                  style={{ color: "var(--clr-amber)" }}
                >
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
                </AuthDownloadLink>
              </div>
              <AuthImg
                src={getDownloadUrl(path)}
                alt={name}
                className="w-full h-auto"
                style={{ maxHeight: 400, objectFit: "contain", background: "white" }}
              />
            </div>
          ))}
        </div>
      )}

      {activeTab === "plots" && mainPlotEntries.length === 0 && (
        <div className="text-center py-6" style={{ color: "var(--clr-text-faint)" }}>
          <p className="text-xs">无图表输出</p>
        </div>
      )}

      {/* 数据文件 Tab */}
      {activeTab === "data" && dataPaths && Object.keys(dataPaths).length > 0 && (
        <div className="space-y-2">
          {Object.entries(dataPaths).map(([name, path]) => (
            <div
              key={name}
              className="flex items-center justify-between px-3 py-2 rounded border"
              style={{ borderColor: "var(--clr-border)", background: "var(--clr-bg-alt)" }}
            >
              <div className="flex items-center gap-2">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="var(--clr-text-muted)" strokeWidth="2" strokeLinecap="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
                <span className="text-xs" style={{ color: "var(--clr-text)" }}>{name.replace(/_(rds|csv|tsv|txt|xlsx?|h5ad|h5seurat|loom)$/i, "").replace(/_/g, " ")}</span>
                <span className="text-[11px]" style={{ color: "var(--clr-text-faint)", fontFamily: "var(--font-mono)" }}>{getDisplayFileName(path)}</span>
              </div>
              <AuthDownloadLink
                url={getDownloadUrl(path)}
                filename={getDisplayFileName(path)}
                className="inline-flex items-center justify-center w-7 h-7 rounded transition-all hover:scale-110"
                style={{ color: "var(--clr-amber)" }}
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
              </AuthDownloadLink>
            </div>
          ))}
        </div>
      )}

      {activeTab === "data" && (!dataPaths || Object.keys(dataPaths).length === 0) && (
        <div className="text-center py-6" style={{ color: "var(--clr-text-faint)" }}>
          <p className="text-xs">无数据文件输出</p>
        </div>
      )}

    </div>
  );
}
