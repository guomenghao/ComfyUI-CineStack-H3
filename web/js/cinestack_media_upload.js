import { api } from "../../scripts/api.js";
import { createUploadId, safeUploadFilename } from "./minimax_gen_timeline.js";
import { t } from "./minimax_i18n.js";

const CHUNK_SIZE = 8 * 1024 * 1024;

/** Send a file to ComfyUI input/ through the Director's sequential chunk route. */
export async function uploadInputChunks(file, {
    filename = safeUploadFilename(file?.name, file?.type),
    onProgress,
} = {}) {
    const uploadId = createUploadId();
    const totalChunks = Math.ceil(file.size / CHUNK_SIZE);
    for (let index = 0; index < totalChunks; index++) {
        const start = index * CHUNK_SIZE;
        const end = Math.min(start + CHUNK_SIZE, file.size);
        const body = new FormData();
        body.append("upload_id", uploadId);
        body.append("chunk_index", String(index));
        body.append("total_chunks", String(totalChunks));
        body.append("filename", filename);
        body.append("chunk", file.slice(start, end), `${filename}.part`);
        const response = await api.fetchApi("/cinestack/h3/upload_chunk", { method: "POST", body });
        if (!response.ok) {
            const message = await response.text();
            throw new Error(message || t("upload.chunkFailed", { status: response.status }));
        }
        const completed = index + 1;
        onProgress?.(completed / totalChunks, completed, totalChunks);
        const data = await response.json();
        if (data.name) return data;
    }
    throw new Error(t("upload.chunkIncomplete"));
}
