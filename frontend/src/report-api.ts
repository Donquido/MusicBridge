import { request, requestResponse } from "./api";

export type ReportFormat = "csv" | "json";

export interface ReportCounts {
  added: number;
  already_present: number;
  skipped: number;
  not_found: number;
  errors: number;
  pending: number;
}

export interface MigrationReport {
  status: string;
  completed_at: string | null;
  error: string | null;
  unique_source_tracks: number;
  source_positions: number;
  destination_positions: number;
  counts: ReportCounts;
  destinations: {
    playlist_id: number;
    kind: "liked_songs" | "private_playlist";
    name: string;
    playlist_url: string | null;
    total_positions: number;
    counts: ReportCounts;
  }[];
}

interface DataScope {
  connections: number;
  migrations: number;
}

export const reportApi = {
  report: (id: number, signal: AbortSignal) =>
    request<MigrationReport>(`/api/migrations/${id}/report?limit=1`, {
      signal,
    }),
  download: async (id: number, format: ReportFormat) => {
    const response = await requestResponse(
      `/api/migrations/${id}/report/export?format=${format}`,
    );
    const address = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = address;
    link.download = `migration-${id}.${format}`;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(address), 1000);
  },
  scope: (connectionId: number | undefined, signal: AbortSignal) =>
    request<DataScope>(
      connectionId === undefined
        ? "/api/data"
        : `/api/data?connection_id=${connectionId}`,
      { signal },
    ),
  disconnect: (id: number) =>
    requestResponse(`/api/connections/${id}`, { method: "DELETE" }),
  deleteHistory: (id: number) =>
    requestResponse(`/api/migrations/${id}`, { method: "DELETE" }),
  clearData: () => requestResponse("/api/data", { method: "DELETE" }),
};
