# scCloud v2 — R 工具函数
# 从旧系统 data_summary.R 提取的公共工具。

#' 判断字符串是否全大写 (用于物种检测)
#' 全大写 → 人类基因 (BRCA1), 首字母大写 → 小鼠基因 (Brca1)
#'
#' @param x 字符串
#' @return logical
is_upper_strict <- function(x) {
    !grepl("[a-z]", x)
}


#' 计算 Seurat::RunTSNE 可接受的 perplexity
#' Rtsne 要求 perplexity 严格小于 (n_cells - 1) / 3。
compute_tsne_perplexity <- function(n_cells, max_perplexity = 30) {
    limit <- (as.numeric(n_cells) - 1) / 3
    perplexity <- min(as.numeric(max_perplexity), limit * (1 - 1e-6))
    if (!is.finite(perplexity) || perplexity <= 0) {
        stop("细胞数不足，无法运行 t-SNE")
    }
    perplexity
}


#' 运行 UMAP；uwot 余弦度量产生非有限图时退回欧氏距离重试
RunUMAPWithFallback <- function(object, reduction = "pca", dims, ...) {
    tryCatch(
        RunUMAP(object = object, reduction = reduction, dims = dims, ...),
        error = function(e) {
            message_text <- conditionMessage(e)
            if (!grepl("Non-finite entries in the input matrix", message_text, fixed = TRUE)) {
                stop(e)
            }
            message("[RunUMAPWithFallback] 余弦 UMAP 产生非有限值，改用欧氏距离重试")
            retry_args <- list(...)
            retry_args$metric <- "euclidean"
            do.call(
                RunUMAP,
                c(list(object = object, reduction = reduction, dims = dims), retry_args)
            )
        }
    )
}


#' 创建 Redis 进度报告函数
#' 替代旧系统的 Sys.sleep 假进度条。
#'
#' @param task_id 任务 UUID
#' @param redis_url Redis 连接 URL
#' @return function(pct, msg) 进度报告函数
create_progress_reporter <- function(task_id, redis_url = NULL) {
    if (is.null(redis_url)) {
        redis_url <- Sys.getenv("REDIS_URL", "redis://redis:6379")
    }

    # 尝试连接 Redis
    tryCatch({
        r <- redux::hiredis(url = redis_url)
        function(pct, msg) {
            r$PUBLISH(
                paste0("task:", task_id, ":progress"),
                jsonlite::toJSON(
                    list(progress = pct, message = msg, task_id = task_id),
                    auto_unbox = TRUE
                )
            )
        }
    }, error = function(e) {
        # Redis 不可用时降级为 console 输出
        message("Redis 不可用，进度将打印到 console: ", e$message)
        function(pct, msg) {
            message(sprintf("[%s] %d%% - %s", task_id, pct, msg))
        }
    })
}
