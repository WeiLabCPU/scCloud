export interface UploadSubmissionState {
  requestId: number;
  loading: boolean;
  error: string | null;
}

export const initialUploadSubmission: UploadSubmissionState = {
  requestId: 0,
  loading: false,
  error: null,
};

type SubmissionAction =
  | { type: "start" | "reset" | "finish"; requestId: number }
  | { type: "error"; requestId: number; error: string };

// 换文件或项目后使用新的请求序号，旧响应不能改变当前错误或提交状态。
export function uploadSubmissionReducer(
  state: UploadSubmissionState,
  action: SubmissionAction,
): UploadSubmissionState {
  if (action.type === "start" || action.type === "reset") {
    return { requestId: action.requestId, loading: action.type === "start", error: null };
  }
  if (action.requestId !== state.requestId) return state;
  if (action.type === "error") return { ...state, error: action.error };
  return { ...state, loading: false };
}
