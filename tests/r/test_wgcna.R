# Rscript tests/r/test_wgcna.R — exercise the real route and RunWGCNA with
# small stand-ins for expensive hdWGCNA operations. No Redis or dataset needed.
plumber <- as.list(parse("r-engine/plumber.R"))
summary_code <- as.list(parse("r-engine/R/data_summary.R"))
for (expr in c(plumber, summary_code)) {
  if (is.call(expr) && identical(expr[[1]], as.name("<-")) &&
      as.character(expr[[2]])[1] %in% c("make_output_name", "write_json_atomic",
        "find_matching_columns", "select_soft_power_threshold", "wgcna_modules",
        "wgcna_plot_grid", "wgcna_panel_size", "save_wgcna_module_plots", "RunWGCNA")) eval(expr)
}
routes <- Filter(function(x) is.call(x) && identical(x[[1]], as.name("function")) &&
                   any(grepl("RunWGCNA(", deparse(x), fixed = TRUE)), plumber)
stopifnot(length(routes) == 1L)
route <- eval(routes[[1]])
`%||%` <- function(x, y) if (is.null(x)) y else x
create_progress_reporter <- function(...) function(...) invisible(NULL)
sync_celltype_from_json <- function(pro, ...) pro
setClass("FakeWGCNA", slots = c(meta.data = "data.frame", misc = "list"))
SetupForWGCNA <- function(obj, wgcna_name, ...) {
  if (wgcna_name != "B cells") stop("no matching cells")
  obj
}
MetacellsByGroups <- NormalizeMetacells <- SetDatExpr <- TestSoftPowers <-
  ConstructNetwork <- ScaleData <- ResetModuleNames <- function(obj, ...) obj
score_wgcna_modules <- function(obj, modules, mods, ...) {
  stopifnot(identical(mods, expected))
  obj
}
GetPowerTable <- function(...) data.frame(Power = 6, SFT.R.sq = 0.9)
GetHubGenes <- function(...) data.frame(gene = "g1")
GetModules <- function(...) data.frame(module = factor(c(expected, "grey"),
                                                       levels = c(expected, "grey", "unused")))
SetModules <- function(obj, members) {
  stopifnot(identical(levels(members$module), c(expected, "grey")))
  obj
}
png <- dev.off <- PlotDendrogram <- ggsave <- function(...) invisible(NULL)
PlotSoftPowers <- PlotKMEs <- function(...) NULL
coord_flip <- RotatedAxis <- scale_color_gradient2 <- function(...) 0

# A wrong default must fail even if both kinds of eigengenes exist.
ModuleEigengenes <- function(obj, group.by.vars = NULL) {
  stopifnot(identical(group.by.vars, if (multi) "Sample" else NULL))
  obj
}
GetMEs <- function(obj, harmonized) {
  stopifnot(!harmonized || multi)
  x <- data.frame(blue = if (harmonized) 2:3 else 1:2, grey = 0)
  if ("red" %in% expected) x$red <- 3:4
  x
}
ModuleConnectivity <- function(obj, harmonized = TRUE, ...) {
  stopifnot(identical(harmonized, multi))
  obj
}
ModuleCorrelogram <- function(obj, features = "hMEs", ...) {
  stopifnot(length(expected) > 1L, identical(features, if (multi) "hMEs" else "MEs"))
  heatmaps <<- heatmaps + 1L
}
Embeddings <- function(obj, reduction) {
  stopifnot(reduction == "umap")
  cbind(c(-1, 1), c(-1, 1))
}
ModuleFeaturePlot <- function(obj, features = "hMEs", module_names, ...) {
  stopifnot(identical(module_names, expected))
  stopifnot(identical(features, if (multi) "hMEs" else "MEs"))
  if (length(expected) == 1L) structure(list(1, 2, 3, 4), class = "ggplot") else as.list(expected)
}
wrap_plots <- function(plots, ncol) {
  if (!is.null(plots)) stopifnot(length(plots) == length(expected), ncol == length(expected))
  NULL
}
DotPlot <- function(obj, features, ...) {
  stopifnot(identical(features, expected), identical(obj@meta.data$blue, if (multi) 2:3 else 1:2))
  0
}

run <- function(types) route(list(postBody = jsonlite::toJSON(
  list(project_path = project, params = list(interest_types = types)), auto_unbox = TRUE)))
wd <- getwd()
# Sample count controls Harmony, independently of the module count.
for (multi in c(FALSE, TRUE)) for (expected in list("blue", c("blue", "red"))) {
  heatmaps <- 0L
  project <- tempfile("wgcna-")
  dir.create(project)
  samples <- factor(c("A", if (multi) "B" else "A"), levels = c("A", "B"))
  obj <- new("FakeWGCNA", meta.data = data.frame(CellType = "B cells", Sample = samples))
  saveRDS(obj, file.path(project, "seurat_annotated.rds"))
  result_file <- file.path(project, "wgcna_result.json")
  err <- tryCatch(run(c("missing", "absent")), error = conditionMessage)
  stopifnot(grepl("[missing] no matching cells", err, fixed = TRUE),
            grepl("[absent] no matching cells", err, fixed = TRUE),
            !file.exists(result_file), identical(getwd(), wd))
  result <- run(c("missing", "B cells", "B cells"))
  saved <- jsonlite::read_json(result_file)
  paths <- unlist(result$data_paths)
  stopifnot(identical(getwd(), wd), saved$status == "partial",
            saved$stats[["B cells"]]$n_modules == length(expected),
            identical(saved$stats[["B cells"]]$harmonized, multi),
            heatmaps == as.integer(length(expected) > 1L),
            saved$failures$missing == "no matching cells",
            all(file.exists(paths)), any(endsWith(paths, "_modules_MEs.rds")),
            any(endsWith(paths, "_modules_hMEs.rds")) == multi)
  stopifnot(run("B cells")$status == "success")
  if (!multi) {
    obj@meta.data$Sample <- c("A", "   ")
    saveRDS(obj, file.path(project, "seurat_annotated.rds"))
    err <- tryCatch(run("B cells"), error = conditionMessage)
    stopifnot(grepl("Sample 列包含缺失或空白样本名", err, fixed = TRUE))
  }
  unlink(project, recursive = TRUE)
}
cat("WGCNA single/multiple samples and failure reporting passed\n")
