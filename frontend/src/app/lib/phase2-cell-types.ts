export interface Phase2Annotation {
  scatter_data?: { celltype?: string[] };
  freq_table?: { CellType: string }[];
  marker_table?: { original_celltype?: string; celltype: string }[];
}

type Group = { cellType: string; refType: string };

export function phase2CellTypes(data: Phase2Annotation) {
  const cells = data.scatter_data?.celltype;
  const names = cells?.length ? cells : data.freq_table?.map(row => row.CellType) ?? [];
  const current = new Set(names.filter(Boolean));
  const types = [...current].sort();

  // 仅在旧名称消失且所有相关簇指向同一新名称时，才迁移已有选择。
  const targets = new Map<string, Set<string>>();
  for (const { original_celltype: old, celltype } of data.marker_table ?? []) {
    if (!old || current.has(old)) continue;
    const group = targets.get(old) ?? new Set<string>();
    group.add(celltype);
    targets.set(old, group);
  }
  function resolve(name: string) {
    if (current.has(name)) return name;
    const group = targets.get(name);
    if (group?.size !== 1) return;
    const [target] = group;
    if (current.has(target)) return target;
  }

  function reconcile(previous: Group[], selected: string[]) {
    const references = new Set<string>();
    const queries = new Set<string>();
    for (const row of previous) {
      const target = resolve(row.cellType);
      if (target) (row.refType === "reference" ? references : queries).add(target);
    }
    // 合并参考和待测类型后不能自动把待测细胞当作正常参考。
    // 始终从最终类型生成分组，避免重复刷新时追加旧行。
    const inferDf = types.map(cellType => ({
      cellType, refType: references.has(cellType) && !queries.has(cellType) ? "reference" : "query",
    }));
    const interests = new Set<string>();
    for (const name of selected) {
      const target = resolve(name);
      if (target) interests.add(target);
    }
    // 首次加载沿用首项默认值。用户清空或选择失效时，不擅自换成其他类型。
    if (!previous.length && !selected.length && types.length) interests.add(types[0]);
    return { inferDf, interestTypes: [...interests] };
  }
  return { types, reconcile };
}
