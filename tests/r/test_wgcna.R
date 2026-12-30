# Rscript tests/r/test_wgcna.R — exercise the real route and RunWGCNA with
# small stand-ins for expensive hdWGCNA operations. No Redis or dataset needed.
plumber <- as.list(parse("r-engine/plumber.R"))
summary_code <- as.list(parse("r-engine/R/data_summary.R"))
for (expr in c(plumber, summary_code)) {
  if (is.call(expr) && identical(expr[[1]], as.name("<-")) &&
      as.character(expr[[2]])[1] %in% c("make_output_name", "write_json_atomic",
        "find_matching_columns", "select_soft_power_threshold", "wgcna_modules", "wgcna_plot_grid", "wgcna_panel_size",
        "save_wgcna_module_plots", "RunWGCNA")) eval(expr)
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
  renamed <<- FALSE
  obj
}
MetacellsByGroups <- NormalizeMetacells <- SetDatExpr <- TestSoftPowers <-
  ConstructNetwork <- ScaleData <- function(obj, ...) obj
ResetModuleNames <- function(obj, ...) { renamed <<- TRUE; obj }
SetModules <- function(obj, modules) {
  stopifnot(setequal(levels(modules$module), c(expected, "grey")))
  obj
}
score_wgcna_modules <- function(obj, modules, mods, ...) {
  stopifnot(identical(mods, expected))
  obj
}
GetPowerTable <- function(...) data.frame(Power = 6, SFT.R.sq = 0.9)
GetHubGenes <- function(...) data.frame(gene = "g1")
# Real assignment tables have one row per gene, including repeated module names.
GetModules <- function(...) {
  assigned <- c(rep(expected, each = 3L), "grey", NA_character_, "")
  data.frame(gene_name = paste0("g", seq_along(assigned)),
             module = factor(assigned, levels = c(rev(expected), "grey", "", "unused")))
}
Embeddings <- function(...) cbind(1:2, c(0, 2))
# Keep real raster/PDF conversion while using small test images.
png <- function(filename, width, height, ...) {
  grDevices::png(filename, width = width / 10, height = height / 10)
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
  stopifnot(renamed, !harmonized || multi)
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
wgcna_feature_plots <- function(obj, mods, me_features) {
  stopifnot(identical(mods, expected),
            identical(me_features, if (multi) "hMEs" else "MEs"))
  rep(list(0), length(mods))
}
DotPlot <- function(obj, features, ...) {
  stopifnot(identical(features, expected), identical(obj@meta.data$blue, if (multi) 2:3 else 1:2))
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
  result <- run(c("missing", "B cells", "B cells"), if (multi) "pdf" else "png")
  saved <- jsonlite::read_json(result_file)
  paths <- unlist(result$data_paths)
  stopifnot(identical(getwd(), wd), saved$status == "partial",
            saved$stats[["B cells"]]$n_modules == length(expected),
            identical(saved$stats[["B cells"]]$harmonized, multi),
            heatmaps == as.integer(length(expected) > 1L),
            saved$failures$missing == "no matching cells",
            all(file.exists(paths)), any(endsWith(paths, "_modules_MEs.rds")),
            any(endsWith(paths, "_modules_hMEs.rds")) == multi)
  if (multi) {
    pdfs <- unlist(saved$plot_paths)
    suffixes <- c("_SoftPower", "_Dendrogram", "_modules_kME", "_modules_hMEs",
                  "_modules_hMEs_DotPlot", if (length(expected) > 1L) "_modules_cor")
    stopifnot(length(pdfs) == length(suffixes), all(endsWith(pdfs, ".pdf")), all(file.exists(pdfs)))
    for (suffix in suffixes) {
      original <- file.path(saved$outdir, "B_cells", paste0("B cells", suffix, ".png"))
      img <- png::readPNG(original, native = TRUE)
      page <- pdfs[endsWith(pdfs, paste0(suffix, ".pdf"))]
      stopifnot(length(page) == 1L)
      if (abs(pdf_ratio(page) - ncol(img) / nrow(img)) >= 0.005) {
        stop("PNG/PDF aspect ratio mismatch: ", suffix)
      }
    }
    cat("WGCNA PNG/PDF ratios passed for", length(expected), "module(s):", suffixes, "\n")
  }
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
