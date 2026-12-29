# Exercise real Seurat/UCell scores without running network inference.
suppressPackageStartupMessages(library(hdWGCNA))
suppressPackageStartupMessages(library(dplyr))  # hdWGCNA 0.3.3 calls top_n() from the search path.
for (expr in as.list(parse("r-engine/R/data_summary.R"))) {
  if (is.call(expr) && identical(expr[[1]], as.name("<-")) &&
      as.character(expr[[2]])[1] %in% c("wgcna_modules", "score_wgcna_modules")) eval(expr)
}

empty <- data.frame(module = factor(c("grey", NA, ""), levels = c("grey", "", "unused")))
err <- tryCatch(wgcna_modules(empty), error = conditionMessage)
stopifnot(grepl("未识别到有效共表达模块", err))

set.seed(19)
counts <- matrix(rpois(3600 * 30, 2), nrow = 3600,
                 dimnames = list(paste0("g", 1:3600), paste0("cell", 1:30)))
obj <- Seurat::NormalizeData(Seurat::CreateSeuratObject(counts), verbose = FALSE)
obj@misc$active_wgcna <- "test"
obj@misc$test <- list()
modules <- data.frame(gene_name = paste0("g", 1:6),
                      module = factor(c(rep("M1", 5), "grey")),
                      kME_M1 = c(0.1, 0.8, 0.9, 0.8, 0.2, 1))
obj <- SetModules(obj, modules)
mods <- wgcna_modules(modules)
stopifnot(identical(mods, "M1"))
# Top two includes a tie at the cutoff, excluding the unassigned grey gene.
expected_genes <- list(M1 = c("g3", "g2", "g4"))
for (method in c("Seurat", "UCell")) {
  obj$scCloudWGCNAScore1 <- 1
  obj$M1scCloudWGCNAScore <- 2
  scored <- score_wgcna_modules(obj, modules, mods, 2, method)
  scores <- GetModuleScores(scored)
  expected <- if (method == "Seurat") {
    Seurat::AddModuleScore(obj, features = expected_genes)
  } else {
    UCell::AddModuleScore_UCell(obj, features = expected_genes)
  }
  stopifnot(identical(scored[[]], obj[[]]), identical(dim(scores), c(30L, 1L)), identical(colnames(scores), mods),
            identical(rownames(scores), colnames(obj)), all(is.finite(scores$M1)),
            isTRUE(all.equal(scores$M1, expected[[]][[ncol(expected[[]])]])))
}

modules$module <- factor(c("M1", "M1", "M2", "M2", "M2", "grey"))
modules$kME_M2 <- rev(modules$kME_M1)
obj <- SetModules(obj, modules)
mods <- wgcna_modules(modules)
for (method in c("Seurat", "UCell")) {
  multi <- score_wgcna_modules(obj, modules, mods, 2, method)
  stopifnot(identical(mods, c("M1", "M2")),
            identical(colnames(GetModuleScores(multi)), mods),
            identical(GetModuleScores(multi),
                      GetModuleScores(ModuleExprScore(obj, n_genes = 2, method = method))))
}
cat("WGCNA zero, single and multi-module scoring checks passed (Seurat/UCell)\n")
