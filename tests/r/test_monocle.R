# Real Monocle/VGAM regression: no network, project data or full pipeline needed.
suppressPackageStartupMessages(library(monocle))
code <- as.list(parse("r-engine/R/data_summary.R"))
for (expr in code) {
  if (is.call(expr) && identical(expr[[1]], as.name("<-")) &&
      as.character(expr[[2]]) %in% c("ensure_monocle_vgam_compat", "RunMonocle")) eval(expr)
}
# Exercise the real entry point before any direct initialization. Stop at its
# first progress callback so no project object or full analysis is needed.
set.seed(23)
entry_data <- data.frame(Pseudotime = seq(0, 1, length.out = 80))
entry_data$expression <- rnbinom(80, mu = exp(1 + 2 * entry_data$Pseudotime), size = 2)
entry_model <- suppressWarnings(VGAM::vglm(expression ~ Pseudotime,
                                          family = VGAM::negbinomial(), data = entry_data))
entry_checked <- FALSE
tryCatch({
  RunMonocle(NULL, progress_callback = function(pct, msg) {
    prediction <- getFromNamespace("responseMatrix", "monocle")(
      list(gene = entry_model), newdata = entry_data)
    stopifnot(identical(dim(prediction), c(1L, 80L)), all(is.finite(prediction)))
    entry_checked <<- TRUE
    stop("monocle entry prediction checked")
  })
}, error = function(e) {
  if (!identical(conditionMessage(e), "monocle entry prediction checked")) stop(e)
})
stopifnot(entry_checked)
ensure_monocle_vgam_compat()
ns <- asNamespace("monocle")
response <- get("responseMatrix", ns)
fit_helper <- get("fit_model_helper", ns)

set.seed(23)
example <- data.frame(Pseudotime = seq(0, 1, length.out = 80))
example$expression <- rnbinom(80, mu = exp(1 + 2 * example$Pseudotime), size = 2)
newdata <- data.frame(Pseudotime = seq(0, 1, length.out = 20))
families <- list(VGAM::negbinomial(), VGAM::negbinomial.size(), VGAM::uninormal())
for (family in families) {
  model <- suppressWarnings(VGAM::vglm(expression ~ Pseudotime, family = family, data = example))
  prediction <- response(list(gene = model), newdata = newdata)
  expected <- as.numeric(predict(model, newdata = newdata, type = "response"))
  stopifnot(identical(dim(prediction), c(1L, 20L)), all(is.finite(prediction)),
            isTRUE(all.equal(as.numeric(prediction), expected)))
}

# Both fitting and prediction must accept a multi-tag negative-binomial family.
Size_Factor <- rep(1, nrow(example))
Pseudotime <- example$Pseudotime
fitted <- fit_helper(example$expression, "~Pseudotime", VGAM::negbinomial(),
                     relative_expr = FALSE, disp_func = function(mu) 0.5)
stopifnot(inherits(fitted, "vglm"), length(fitted@family@vfamily) > 1L,
          all(is.finite(response(list(gene = fitted), newdata = newdata))))

# Exercise the real heatmap call chain used at 78%, including smooth-curve fitting.
counts <- sapply(seq_len(12), function(i) {
  rnbinom(nrow(example), mu = exp(1 + (i / 4) * example$Pseudotime), size = 2)
})
counts <- Matrix::Matrix(t(counts), sparse = TRUE)
rownames(counts) <- paste0("gene", seq_len(nrow(counts)))
colnames(counts) <- paste0("cell", seq_len(ncol(counts)))
pd <- new("AnnotatedDataFrame", data = data.frame(Pseudotime = example$Pseudotime,
            row.names = colnames(counts)))
fd <- new("AnnotatedDataFrame", data = data.frame(gene_short_name = rownames(counts),
            row.names = rownames(counts)))
cd <- newCellDataSet(counts, phenoData = pd, featureData = fd,
                     expressionFamily = VGAM::negbinomial.size())
sizeFactors(cd) <- 1
cd@expressionFamily <- VGAM::negbinomial()
cd@dispFitInfo[["blind"]] <- new.env()
cd@dispFitInfo[["blind"]]$disp_func <- function(mu) rep(0.5, length(mu))
plot_file <- tempfile(fileext = ".pdf")
pdf(plot_file)
heatmap <- plot_pseudotime_heatmap(cd, num_clusters = 4, return_heatmap = TRUE)
dev.off()
unlink(plot_file)
stopifnot(inherits(heatmap, "pheatmap"), inherits(heatmap$gtable, "gtable"))

# Reapplying the compatibility hook must leave the already-fixed functions intact.
before <- lapply(c("responseMatrix", "fit_model_helper"), get, envir = ns)
ensure_monocle_vgam_compat()
after <- lapply(c("responseMatrix", "fit_model_helper"), get, envir = ns)
stopifnot(identical(before, after))
cat("Monocle multi-family VGAM fitting, prediction and heatmap regression passed\n")
