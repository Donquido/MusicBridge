import { post, request } from "./api";

export type MatchFilter =
  | "attention"
  | "all"
  | "MATCHED"
  | "REVIEW_REQUIRED"
  | "NOT_FOUND"
  | "UNAVAILABLE"
  | "ERROR"
  | "SKIPPED"
  | "PENDING";
export type MatchOrder = "source" | "score_asc" | "score_desc";

interface TrackMetadata {
  artists: string[];
  album?: string | null;
  duration_ms?: number | null;
  cover_url?: string | null;
  versions?: string[];
}

export interface SourceTrack extends TrackMetadata {
  explicit?: boolean;
  isrc?: string | null;
  id: number;
  source_id: string;
  title: string;
  source_url?: string;
  version?: string | null;
}

export interface Candidate extends TrackMetadata {
  external_ids_isrc?: string | null;
  id: string;
  name: string;
  url?: string | null;
  score?: number | null;
  is_playable?: boolean | null;
  restriction?: string | null;
  criteria?: { name: string; score: number | null; effective_weight: number }[];
  reasons?: string[];
}

export interface Match {
  version?: number;
  pending_spotify_id?: string | null;
  id: number;
  status: string;
  target_track_id: string | null;
  confidence: number | null;
  candidates: Candidate[];
  manually_selected: boolean;
  error: string | null;
  reasons: string[];
}

export interface MatchDetail extends Match {
  migration_id: number;
  track: SourceTrack;
}

export interface OrderPlaylist {
  id: number;
  name: string;
  likes: boolean;
}
export type OrderView = "compare" | "spotify";
export type OrderFilter = "all" | "gaps" | "ready" | "repeats";
export type OrderAction = "move" | "reset" | "undo" | "discard" | "apply";
export interface OrderPage {
  draft?: {
    version: number;
    changed: boolean;
    undo: boolean;
    pending: boolean;
    differences: number;
    target_id: string | null;
    snapshot: string | null;
    can_apply: boolean;
    move: { start: number; length: number; before: number } | null;
  };
  source_total: number;
  destination_total: number;
  total: number;
  liked_total: number | null;
  ordered: boolean;
  affected?: {
    playlist_id: number;
    name: string;
    count: number;
    positions: number[];
  }[];
  items: {
    position: number;
    draft_position?: number;
    recorded_position?: number | null;
    target_position: number | null;
    decision: string;
    error: string | null;
    occurrences: number;
    track: SourceTrack | null;
    match: Match | null;
  }[];
}
export type LikeGroup = "new" | "unresolved" | "transferred";
export type LikeSummary = Record<LikeGroup, number> & {
  previous_id: number | null;
  restore: boolean;
};
export interface MatchPage {
  like_summary?: LikeSummary;
  reuse_likes_playlist_id?: number;
  order_playlists?: OrderPlaylist[];
  copy_likes_to_playlist?: boolean;
  offset: number;
  limit: number;
  total: number;
  migration_status: string;
  local_review?: boolean;
  staged_enabled?: boolean;
  staged_started?: boolean;
  resume_at?: string | null;
  items: { track: SourceTrack; match: Match | null }[];
}

interface MatchQuery {
  like_group?: LikeGroup;
  status: MatchFilter;
  sort?: MatchOrder;
  q?: string;
  offset?: number;
  limit: number;
  after_track_id?: number;
}

export interface ImportPreview {
  like_summary?: LikeSummary;
  revision?: number;
  remaining?: {
    search: number;
    review: number;
    gaps: number;
    backfill: number;
  };
  target_connection_id: number;
  preview_token: string;
  confirmed: boolean;
  can_confirm: boolean;
  blockers: string[];
  total_positions: number;
  ready_positions: number;
  excluded: Record<string, number>;
  destination_items: number;
  collections: {
    playlist_id: number;
    name: string;
    total_positions: number;
    ready_positions: number;
    destinations: {
      kind: "liked_songs" | "private_playlist";
      name: string;
      item_count: number;
      reuse_id?: string;
    }[];
  }[];
}

type Decision =
  | { action: "skip" | "reset" }
  | { action: "select"; candidate_id: string }
  | { action: "select"; spotify_track: string; local_only?: boolean };

export const reviewApi = {
  changeOrder: (
    id: number,
    playlist: number,
    action: OrderAction,
    draft: NonNullable<OrderPage["draft"]>,
    copy: boolean,
    source?: number,
    to?: number,
  ) =>
    post<{ ok: boolean }>(`/api/migrations/${id}/playlists/${playlist}/order`, {
      action,
      version: draft.version,
      copy_likes_to_playlist: copy,
      source,
      to,
      ...(action === "apply"
        ? { target_id: draft.target_id, snapshot: draft.snapshot }
        : {}),
    }),
  order: (
    id: number,
    params: {
      playlist_id: number;
      order_view: OrderView;
      order_filter: OrderFilter;
      copy_likes_to_playlist: boolean;
      offset: number;
      limit: number;
      changed_track_id?: number;
    },
    signal: AbortSignal,
  ) =>
    request<OrderPage>(
      `/api/migrations/${id}/tracks?${new URLSearchParams(
        Object.entries(params)
          .filter(([, v]) => v !== undefined)
          .map(([k, v]) => [k, String(v)]),
      )}`,
      { signal },
    ),
  tracks: (id: number, query: MatchQuery, signal?: AbortSignal) =>
    request<MatchPage>(
      `/api/migrations/${id}/tracks?${new URLSearchParams(Object.entries(query).map(([key, value]) => [key, String(value)]))}`,
      { signal },
    ),
  forget: (id: number) =>
    request<MatchDetail>(`/api/matches/${id}/cache`, { method: "DELETE" }),
  match: (id: number, signal: AbortSignal) =>
    request<MatchDetail>(`/api/matches/${id}`, { signal }),
  decide: (id: number, decision: Decision & { version?: number }) =>
    request<MatchDetail>(`/api/matches/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(decision),
    }),
  search: (id: number, query: string, version?: number) =>
    post<MatchDetail>(`/api/matches/${id}/search`, {
      query: query || undefined,
      version,
    }),
  bulk: (
    id: number,
    action: "search" | "skip",
    matchIds: number[],
    versions?: Record<number, number>,
  ) =>
    post<{ updated_match_ids: number[] }>(
      `/api/migrations/${id}/matches/${action}`,
      {
        match_ids: matchIds,
        versions,
      },
    ),
  preview: (id: number, signal: AbortSignal, copy?: boolean, staged = false) =>
    request<ImportPreview>(
      `/api/migrations/${id}/preview${copy === undefined ? "" : "?copy_likes_to_playlist=" + copy}${staged ? (copy === undefined ? "?" : "&") + "staged=true" : ""}`,
      { signal },
    ),
  confirm: (id: number, token: string, copy?: boolean, staged = false) =>
    post<ImportPreview>(`/api/migrations/${id}/import`, {
      preview_token: token,
      ...(staged ? { staged: true } : {}),
      copy_likes_to_playlist: copy,
    }),
};
