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
# Feed the real route small landscape and portrait PNGs instead of full plots.
png <- function(filename, ...) {
  portrait <- endsWith(filename, "_modules_kME.png")
  grDevices::png(filename, width = if (portrait) 40 else 80, height = if (portrait) 80 else 40)
  grid::grid.rect()
}
PlotDendrogram <- ggsave <- function(...) invisible(NULL)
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
wgcna_feature_plots <- function(obj, mods, me_features) {
  stopifnot(identical(mods, "B-M1"))
  stopifnot(identical(me_features, if (multi) "hMEs" else "MEs"))
  list(0)
}
DotPlot <- function(obj, features, ...) {
  stopifnot(identical(features, "blue"), identical(obj@meta.data$blue, if (multi) 2:3 else 1:2))
  0
}

run <- function(types, format = "png") route(list(postBody = jsonlite::toJSON(
  list(project_path = project, params = list(interest_types = types, plot_format = format)), auto_unbox = TRUE)))

# grDevices::pdf writes the page's MediaBox outside the binary content stream.
pdf_ratio <- function(path) {
  lines <- readLines(path, warn = FALSE, skipNul = TRUE)
  box <- grep("/MediaBox", lines, fixed = TRUE, value = TRUE, useBytes = TRUE)
  stopifnot(length(box) == 1L)
  coords <- sub(".*?/MediaBox *\\[([^]]+)\\].*", "\\1", box, perl = TRUE, useBytes = TRUE)
  bounds <- scan(text = coords, quiet = TRUE)
  stopifnot(length(bounds) == 4L)
  (bounds[3] - bounds[1]) / (bounds[4] - bounds[2])
}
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
  result <- run(c("missing", "B cells"), if (multi) "pdf" else "png")
  saved <- jsonlite::read_json(result_file)
  paths <- unlist(result$data_paths)
  stopifnot(identical(getwd(), wd), saved$stats[["B cells"]]$n_modules == 1,
            saved$failures$missing == "no matching cells",
            all(file.exists(paths)), any(endsWith(paths, "_modules_MEs.rds")),
            any(endsWith(paths, "_modules_hMEs.rds")) == multi)
  if (multi) {
    pdfs <- unlist(saved$plot_paths)
    stopifnot(length(pdfs) > 0L, all(endsWith(pdfs, ".pdf")), all(file.exists(pdfs)))
    for (suffix in c("_modules_kME", "_modules_hMEs")) {
      original <- file.path(saved$outdir, "B_cells", paste0("B cells", suffix, ".png"))
      img <- png::readPNG(original, native = TRUE)
      page <- pdfs[endsWith(pdfs, paste0(suffix, ".pdf"))]
      stopifnot(length(page) == 1L, abs(pdf_ratio(page) - ncol(img) / nrow(img)) < 0.005)
    }
    cat("WGCNA landscape and portrait PNG/PDF ratios passed\n")
  }
  unlink(project, recursive = TRUE)
}
cat("WGCNA single/multiple samples and failure reporting passed\n")
