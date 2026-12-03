import { ApiError } from "@/lib/api";

export default function ErrorBox({ error }: { error: unknown }) {
  const message = error instanceof ApiError ? error.message : "讀取資料時發生錯誤";
  return <div className="error">{message}</div>;
}
