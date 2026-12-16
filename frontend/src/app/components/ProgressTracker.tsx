/**
 * scCloud v2 — 任务进度追踪组件
 *
 * 使用 useRef 而非闭包变量管理 done 状态，防止 React StrictMode 双重挂载导致的死锁。
 * 优先使用轮询（WebSocket 未启用时），每 2 秒检查一次任务状态。
 */
"use client";

import { useEffect, useRef, useState } from "react";
import { connectTaskWS, getTask, type Task } from "../lib/api";

interface ProgressTrackerProps {
  taskId: string | null;
  stepLabel: string;
  onComplete?: (task: Task) => void;
  onError?: (error: string) => void;
}

export default function ProgressTracker({
  taskId,
  stepLabel,
  onComplete,
  onError,
}: ProgressTrackerProps) {
  const [progress, setProgress] = useState(0);
  const [message, setMessage] = useState("等待开始...");
  const [status, setStatus] = useState<Task["status"]>("pending");

  // 用 ref 持有回调，避免 stale closure 问题
  const onCompleteRef = useRef(onComplete);
  const onErrorRef    = useRef(onError);
  useEffect(() => { onCompleteRef.current = onComplete; }, [onComplete]);
  useEffect(() => { onErrorRef.current = onError; }, [onError]);

  const wsRef   = useRef<WebSocket | null>(null);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);
  // doneRef 用 ref 确保跨 effect 清理时仍能正确读写
  const doneRef = useRef(false);
  // 单调递增保护：防止轮询返回旧 DB 值导致进度回退
  const maxProgressRef = useRef(0);

  /** 只允许进度单调递增，防止 WS 和轮询竞态导致回退 */
  const safeSetProgress = (p: number) => {
    if (p > maxProgressRef.current) {
      maxProgressRef.current = p;
      setProgress(p);
    }
  };

  useEffect(() => {
    if (!taskId) return;

    // 每次 taskId 变化时完整重置
    doneRef.current = false;
    maxProgressRef.current = 0;
    setProgress(0);
    setMessage("正在连接...");
    setStatus("pending");

    /**
     * fireDone 必须是同步的（不含 await）:
     * 如果 setStatus("completed") 先执行导致 ProgressTracker 返回 null，
     * 而 onComplete 延后到 await 之后才调用，父组件就会出现
     * "进度条消失但 spinner 还在" 的中间态闪烁。
     */
    const fireDone = (task?: Task) => {
      if (doneRef.current) return;
      doneRef.current = true;
      setStatus("completed");
      setMessage("✅ 分析完成");
      setProgress(100);
      if (pollRef.current) { clearInterval(pollRef.current); pollRef.current = null; }
      wsRef.current?.close();
      // 同步通知父组件 — 继承已知信息，防止 step 丢失
      onCompleteRef.current?.(task ?? { id: taskId, status: "completed", progress: 100, step: "unknown" } as Task);
    };

    const fireError = (msg: string) => {
      if (doneRef.current) return;
      doneRef.current = true;
      setStatus("failed");
      setMessage(`❌ ${msg}`);
      if (pollRef.current) { clearInterval(pollRef.current); pollRef.current = null; }
      wsRef.current?.close();
      onErrorRef.current?.(msg);
    };

    // 先立即检查一次当前状态（避免已完成任务显示 pending）
    getTask(taskId).then((task) => {
      if (doneRef.current) return;
      setStatus(task.status);
      safeSetProgress(task.progress ?? 0);
      if (task.status === "completed") fireDone(task);
      else if (task.status === "failed") fireError(task.error_msg || "任务失败");
      else if (task.status === "cancelled") fireError("任务已取消");
      else if (task.status === "running") {
        const desc = task.progress_message || `正在执行 ${stepLabel}...`;
        setMessage(`${desc} (${task.progress}%)`);
      }
    }).catch(() => { /* 忽略初始检查错误 */ });

    // 尝试 WebSocket 连接
    try {
      const ws = connectTaskWS(
        taskId,
        (data) => {
          if (doneRef.current) return;
          safeSetProgress(data.progress);
          setMessage(data.message || `进度 ${data.progress}%`);
          if (data.progress > 0) setStatus("running");
        },
        () => fireDone(),
        () => { /* WS 错误时静默降级到轮询，不锁死 doneRef */ }
      );
      wsRef.current = ws;
    } catch {
      /* WebSocket 不可用，退回轮询 */
    }

    // 轮询备选：每 2 秒检查一次
    pollRef.current = setInterval(async () => {
      if (doneRef.current) { clearInterval(pollRef.current!); return; }
      try {
        const task = await getTask(taskId);
        if (doneRef.current) return;
        setStatus(task.status);
        safeSetProgress(task.progress ?? 0);
        if (task.status === "running") {
          const desc = task.progress_message || `正在执行 ${stepLabel}...`;
          setMessage(`${desc} (${task.progress}%)`);
        }
        else if (task.status === "completed") fireDone(task);
        else if (task.status === "failed") fireError(task.error_msg || "任务失败");
        else if (task.status === "cancelled") fireError("任务已取消");
      } catch { /* 忽略轮询错误 */ }
    }, 2000);

    return () => {
      doneRef.current = true; // 组件卸载时阻止所有后续回调
      if (pollRef.current) { clearInterval(pollRef.current); pollRef.current = null; }
      wsRef.current?.close();
    };
  }, [taskId, stepLabel]);

  if (!taskId) return null;
  if (status === "completed" || status === "failed") return null;

  const barColor = {
    pending:   "bg-[#E0DCD6]",
    running:   "bg-gradient-to-r from-[#C86019] to-[#E07828]",
    completed: "bg-[#2D8A56]",
    failed:    "bg-[#B85450]",
    cancelled: "bg-[#E0DCD6]",
  }[status];

  const dotColor = {
    pending:   "bg-[#999]",
    running:   "bg-[#C86019] animate-pulse",
    completed: "bg-[#2D8A56]",
    failed:    "bg-[#B85450]",
    cancelled: "bg-[#999]",
  }[status];

  return (
    <div className="space-y-3 animate-fade-in">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <div className={`w-2 h-2 rounded-full ${dotColor}`}></div>
          <span className="text-sm font-medium" style={{ color: "var(--clr-dark)" }}>{stepLabel}</span>
        </div>
        <span className="text-xs" style={{ fontFamily: "var(--font-mono)", color: "var(--clr-text-muted)" }}>
          {progress}%
        </span>
      </div>

      <div className="h-2 rounded-full overflow-hidden" style={{ background: "var(--clr-border)" }}>
        <div
          className={`h-full rounded-full transition-all duration-500 ease-out ${barColor}`}
          style={{ width: `${Math.max(progress, 2)}%` }}
        />
      </div>

      <p className="text-xs" style={{ color: "var(--clr-text-muted)" }}>{message}</p>
    </div>
  );
}
