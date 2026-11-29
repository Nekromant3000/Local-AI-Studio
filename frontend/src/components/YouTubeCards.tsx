import { useMemo } from "react";
import type { DisplayTurn } from "../types";
import { extractUrls } from "../lib/links";
import { extractYoutubeIdFromString, extractYoutubeLink } from "../lib/youtube";
import YouTubeCard from "./YouTubeCard";

type MessageAttachment = DisplayTurn["attachments"][number];

interface YouTubeCardsProps {
  turn: DisplayTurn;
  /** video_id уже собранные родителем (он их же отдаёт в AttachmentGrid). */
  videoIds?: string[];
}

// YouTube-видео пользовательского сообщения: ссылки в тексте, слот
// `youtubeVideo` и легаси GAS `fileData.fileUri` — тот же набор источников,
// что в backend `iter_chat_video_ids`. Карточки — отдельным блоком НАД
// текстом сообщения, вертикальным столбиком (без горизонтальных слайдеров).
export default function YouTubeCards({ turn, videoIds }: YouTubeCardsProps) {
  const ids = useMemo(
    () => videoIds ?? collectVideoIds(turn),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [turn, videoIds],
  );
  if (!ids.length) return null;
  const stubs = hiddenStubsByVideo(turn, ids);
  return (
    <div className="flex w-full flex-col items-end gap-3">
      {ids.map((id) => (
        <YouTubeCard key={id} videoId={id} hiddenStubs={stubs.get(id) ?? []} />
      ))}
    </div>
  );
}

/** Скрытые заглушки вложений, сгруппированные по video_id (карточка даёт их удалить). */
function hiddenStubsByVideo(turn: DisplayTurn, ids: string[]): Map<string, MessageAttachment[]> {
  const map = new Map<string, MessageAttachment[]>();
  for (const attachment of turn.attachments) {
    if (!isHiddenYoutubeAttachment(attachment, ids)) continue;
    const id = attachmentYoutubeId(attachment);
    if (!id) continue;
    const list = map.get(id) ?? [];
    list.push(attachment);
    map.set(id, list);
  }
  return map;
}

const VIDEO_ID_RE = /^[0-9A-Za-z_-]{11}$/;

export function collectVideoIds(turn: DisplayTurn): string[] {
  const seen = new Set<string>();
  const ids: string[] = [];
  const add = (candidate: string | null | undefined) => {
    if (!candidate || !VIDEO_ID_RE.test(candidate) || seen.has(candidate)) return;
    seen.add(candidate);
    ids.push(candidate);
  };

  for (const attachment of turn.attachments) {
    add(attachmentYoutubeId(attachment));
  }

  for (const { chunk } of turn.chunks) {
    const fileData = chunk.fileData as { fileUri?: string; mimeType?: string } | undefined;
    if (fileData && typeof fileData.fileUri === "string") {
      add(extractYoutubeIdFromString(fileData.fileUri));
    }
  }

  for (const url of extractUrls(turn.text)) {
    add(extractYoutubeLink(url)?.id);
  }

  return ids;
}

/** video_id вложения, если оно указывает на YouTube (слот `youtubeVideo`/легаси fileUri). */
export function attachmentYoutubeId(attachment: MessageAttachment): string | null {
  const rawId = String(attachment.obj.id || attachment.meta?.youtubeId || "");
  const fromId =
    (VIDEO_ID_RE.test(rawId) ? rawId : null) ??
    extractYoutubeLink(rawId)?.id ??
    extractYoutubeIdFromString(rawId);
  return (
    fromId ??
    extractYoutubeIdFromString(String(attachment.obj.url || attachment.obj.localPath || ""))
  );
}

/**
 * Серая заглушка YouTube-вложения (`application/octet-stream`) уже показана
 * полноценной карточкой этого же ролика — второй раз её рисуем незачем.
 */
export function isHiddenYoutubeAttachment(
  attachment: MessageAttachment,
  videoIds: string[] | Set<string>,
): boolean {
  if (attachment.slot !== "youtubeVideo" && attachment.meta?.slot !== "youtubeVideo") {
    return false;
  }
  const id = attachmentYoutubeId(attachment);
  if (!id) return false;
  return videoIds instanceof Set ? videoIds.has(id) : videoIds.includes(id);
}
