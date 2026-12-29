#!/usr/bin/env Rscript
# 验证 r-engine/worker.R 在启动日志中对 REDIS_URL 密码做脱敏，且不直接打印明文 redis_url。

worker_path <- "r-engine/worker.R"
if (!file.exists(worker_path)) {
  stop("missing worker.R at ", worker_path)
}

worker_lines <- readLines(worker_path, warn = FALSE)
worker_src <- paste(worker_lines, collapse = "\n")

if (!grepl("redact_redis_url\\(redis_url\\)", worker_src)) {
  stop("worker.R must log redact_redis_url(redis_url) instead of raw redis_url")
}
if (grepl("BRPOP[^\\n]*,\\s*redis_url\\s*\\)", worker_src)) {
  stop("worker.R still logs raw redis_url in startup BRPOP message")
}

exprs <- parse(file = worker_path)
test_env <- new.env(parent = baseenv())
found <- FALSE
for (e in exprs) {
  if (is.call(e) && length(e) >= 3 && identical(e[[2]], as.name("redact_redis_url"))) {
    eval(e, envir = test_env)
    found <- TRUE
    break
  }
}
if (!found || !is.function(test_env$redact_redis_url)) {
  stop("redact_redis_url() function not found in r-engine/worker.R")
}

redact <- test_env$redact_redis_url

assert_eq <- function(actual, expected, label) {
  if (!identical(actual, expected)) {
    stop(sprintf("[%s] expected %s, got %s", label, shQuote(expected), shQuote(actual)))
  }
}

assert_eq(
  redact("redis://:supersecret123@redis:6379/0"),
  "redis://:***@redis:6379/0",
  "password-only redis url"
)
assert_eq(
  redact("redis://default:myPass99@redis:6379/0"),
  "redis://default:***@redis:6379/0",
  "user+password redis url"
)
assert_eq(
  redact("rediss://:p@ss@word@secure.redis:6380/1"),
  "rediss://:***@secure.redis:6380/1",
  "rediss url with @ inside password"
)
assert_eq(
  redact("redis://127.0.0.1:6380/0"),
  "redis://127.0.0.1:6380/0",
  "no-auth redis url unchanged"
)
assert_eq(redact(""), "", "empty string")

cat("[PASS] worker.R REDIS_URL redaction tests passed\n")
