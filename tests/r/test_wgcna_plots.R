# Exercise the production hdWGCNA call with a tiny, precomputed UMAP.
suppressPackageStartupMessages({ library(ggplot2); library(patchwork); library(hdWGCNA) })
for (expr in as.list(parse("r-engine/R/data_summary.R"))) {
  if (is.call(expr) && identical(expr[[1]], as.name("<-")) &&
      as.character(expr[[2]])[1] %in% c("wgcna_plot_grid", "wgcna_panel_size",
        "wgcna_feature_plots", "save_wgcna_module_plots")) eval(expr)
}
cells <- paste0("cell", 1:4)
genes <- paste0("g", 1:3)
seu <- SeuratObject::CreateSeuratObject(matrix(1L, 3, 4, dimnames = list(genes, cells)))
umap <- cbind(UMAP_1 = 1:4, UMAP_2 = c(2, 1, 4, 3))
rownames(umap) <- cells
seu[["umap"]] <- SeuratObject::CreateDimReducObject(embeddings = umap, key = "UMAP_", assay = "RNA")
seu@misc$active_wgcna <- "test"
seu@misc$test <- list()
seu <- SetModules(seu, data.frame(gene_name = genes, module = factor(c("M1", "M2", "M3")),
                                  color = c("red", "blue", "green")))
mes <- data.frame(M1 = c(2, -2, 1, -1), M2 = c(-1, 1, -2, 2), M3 = 1:4, row.names = cells)
seu <- SetMEs(seu, mes, harmonized = FALSE)
seu <- SetMEs(seu, -mes, harmonized = TRUE)
for (mode in c("MEs", "hMEs")) {
  requested <- if (mode == "MEs") "M2" else c("M2", "M1")
  plots <- wgcna_feature_plots(seu, requested, mode)
  stopifnot(length(plots) == length(requested))
  for (i in seq_along(requested)) {
    mod <- requested[i]
    values <- if (mode == "MEs") mes[[mod]] else -mes[[mod]]
    # The x coordinates identify the original cells after low-to-high sorting.
    x <- ggplot_build(plots[[i]])$data[[1]]$x
    stopifnot(identical(plots[[i]]$labels$title, mod), identical(as.numeric(x), as.numeric(order(values))))
  }
}
cat("hdWGCNA", as.character(packageVersion("hdWGCNA")), "module selection and point ordering passed\n")

# Use opaque panels for deterministic image area checks, including large grids.
for (n in 1:10) {
  grid <- wgcna_plot_grid(n)
  stopifnot(grid$cols == c(1, 2, 3, 2, 3, 3, 4, 4, 4, 4)[n],
            grid$rows == ceiling(n / grid$cols))
}

wide <- cbind(c(-2, 2), c(-1, 1))
stopifnot(identical(wgcna_panel_size(wide, 1), c(1010, 540)),
          identical(wgcna_panel_size(wide[, 2:1], 1), c(560, 990)),
          identical(wgcna_panel_size(wide * 0, 1), c(1010, 990)))

setClass("PlotInput", slots = c(meta.data = "data.frame"))
obj <- new("PlotInput", meta.data = data.frame(CellType = "B cells"))
panel <- ggplot() + theme_void() +
  theme(panel.background = element_rect(fill = "navy", colour = NA), aspect.ratio = 1,
        plot.margin = margin(5, 5, 5, 5))
Embeddings <- function(obj, reduction) {
  stopifnot(reduction == "umap")
  cbind(c(-1, 1), c(-1, 1))
}
wgcna_feature_plots <- function(obj, mods, me_features) rep(list(panel), length(mods))
GetModules <- function(obj) data.frame(module = factor(mods))
PlotKMEs <- function(obj, ncol, ...) {
  stopifnot(ncol == if (n == 1) 1 else 3)
  wrap_plots(rep(list(panel), n), ncol = ncol)
}
ModuleCorrelogram <- function(...) print(panel)
DotPlot <- function(...) ggplot()
RotatedAxis <- function() theme_void()
out <- tempfile()
dir.create(out)
for (n in c(1, 5)) {
  mods <- paste0("M", seq_len(n))
  save_wgcna_module_plots(obj, out, "B", mods, "MEs", mods)
  read_plot <- function(key) png::readPNG(file.path(out, paste0("B_modules_", key, ".png")), native = TRUE)
  img <- read_plot("hMEs")
  if (n == 1) {
    # A correctly sized canvas alone is insufficient: the actual panel must fill it.
    stopifnot(nrow(img) == 990, ncol(img) == 1010, mean(img == img[500, 500]) > 0.8,
              img[500, 500] != img[1, 1], !file.exists(file.path(out, "B_modules_cor.png")))
  } else {
    stopifnot(ncol(img) == 3 * 810, nrow(img) == 2 * 790, mean(img == img[400, 400]) > 0.65,
              nrow(read_plot("cor")) == ncol(read_plot("cor")))
  }
  kme <- read_plot("kME")
  stopifnot(ncol(kme) == if (n == 1) 1000 else 3000,
            nrow(kme) == if (n == 1) 950 else 1480,
            nrow(read_plot("hMEs_DotPlot")) == max(620, 360 + 85 * n))
}
unlink(out, recursive = TRUE)
cat("WGCNA panel layout and occupied image area passed\n")

# Read the actual PNGs. The near-square grids hit the area cap, while
# the tall single-cell-type DotPlot hits the edge cap first.
n <- 101L
mods <- paste0("M", seq_len(n))
PlotKMEs <- function(obj, ncol, ...) {
  stopifnot(ncol == 9L, wgcna_plot_grid(n)$rows == 12L)
  panel
}
dir.create(out)
save_wgcna_module_plots(obj, out, "Large", mods, "MEs", mods)
original <- list(kME = c(9000, 8880), hMEs = c(7290, 9480),
                 cor = c(3200, 3200), hMEs_DotPlot = c(1000, 8945))
for (key in names(original)) {
  img <- png::readPNG(file.path(out, paste0("Large_modules_", key, ".png")),
                      native = TRUE, info = TRUE)
  size <- c(ncol(img), nrow(img))
  dpi <- round(attr(img, "info")$dpi)
  cat(key, "PNG:", size, "pixels at", dpi, "dpi\n")
  stopifnot(prod(size) <= 8e6, max(size) <= 8000, length(dpi) == 2L, all(dpi > 0),
            all(abs(size / dpi - original[[key]] / 160) < 0.03))
}
unlink(out, recursive = TRUE)
cat("WGCNA large-grid scaling passed\n")
