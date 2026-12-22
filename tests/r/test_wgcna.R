# Rscript tests/r/test_wgcna.R — exercise the real route and RunWGCNA with
# small stand-ins for expensive hdWGCNA operations. No Redis or dataset needed.
plumber <- as.list(parse("r-engine/plumber.R"))
summary_code <- as.list(parse("r-engine/R/data_summary.R"))
for (expr in c(plumber, summary_code)) {
  if (is.call(expr) && identical(expr[[1]], as.name("<-")) &&
      as.character(expr[[2]])[1] %in% c("make_output_name", "write_json_atomic",
        "find_matching_columns", "select_soft_power_threshold", "wgcna_plot_grid",
        "wgcna_panel_size", "save_wgcna_module_plots", "RunWGCNA")) eval(expr)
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
  ConstructNetwork <- ScaleData <- ResetModuleNames <- ModuleExprScore <- function(obj, ...) obj
GetPowerTable <- function(...) data.frame(Power = 6, SFT.R.sq = 0.9)
GetModules <- function(...) data.frame(module = factor(c("B-M1", "B-M1", "grey")))
GetHubGenes <- function(...) data.frame(gene = "g1")
Embeddings <- function(...) cbind(1:2, 1:2)
png <- dev.off <- PlotDendrogram <- ggsave <- function(...) invisible(NULL)
PlotSoftPowers <- PlotKMEs <- wrap_plots <- function(...) NULL
coord_flip <- RotatedAxis <- scale_color_gradient2 <- function(...) 0

# A wrong default must fail even if both kinds of eigengenes exist.
ModuleEigengenes <- function(obj, group.by.vars = NULL) {
  stopifnot(identical(group.by.vars, if (multi) "Sample" else NULL))
  obj
}
GetMEs <- function(obj, harmonized) {
  stopifnot(!harmonized || multi)
  data.frame(blue = if (harmonized) 2:3 else 1:2, grey = 0)
}
ModuleConnectivity <- function(obj, harmonized = TRUE, ...) {
  stopifnot(identical(harmonized, multi))
  obj
}
ModuleCorrelogram <- function(...) stop("No correlation for a single module")
ModuleFeaturePlot <- function(obj, features = "hMEs", module_names, ...) {
  stopifnot(identical(module_names, "B-M1"))
  stopifnot(identical(features, if (multi) "hMEs" else "MEs"))
  list(0)
}
DotPlot <- function(obj, features, ...) {
  stopifnot(identical(features, "blue"), identical(obj@meta.data$blue, if (multi) 2:3 else 1:2))
  0
}

run <- function(types) route(list(postBody = jsonlite::toJSON(
  list(project_path = project, params = list(interest_types = types)), auto_unbox = TRUE)))
wd <- getwd()
for (multi in c(FALSE, TRUE)) {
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
  result <- run(c("missing", "B cells"))
  saved <- jsonlite::read_json(result_file)
  paths <- unlist(result$data_paths)
  stopifnot(identical(getwd(), wd), saved$stats[["B cells"]]$n_modules == 1,
            saved$failures$missing == "no matching cells",
            all(file.exists(paths)), any(endsWith(paths, "_modules_MEs.rds")),
            any(endsWith(paths, "_modules_hMEs.rds")) == multi)
  unlink(project, recursive = TRUE)
}
cat("WGCNA single/multiple samples and failure reporting passed\n")
