// 服务端以 MiB 为单位；对小文件切换单位，避免四舍五入成 0 MB。
export function formatUploadSize(mb?: number): string {
  if (mb == null || !Number.isFinite(mb) || mb <= 0) return "—";
  if (mb < 1 / 1024) return `${Math.max(1, Math.round(mb * 1024 ** 2))} B`;
  if (mb < 1) return `${Number((mb * 1024).toFixed(2))} KB`;
  return `${Number(mb.toFixed(2))} MB`;
}
