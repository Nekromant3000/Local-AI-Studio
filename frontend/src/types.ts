export type Role = "user" | "model";

export type AttachmentSlot =
  | "driveImage"
  | "inlineImage"
  | "driveDocument"
  | "inlineFile"
  | "driveVideo"
  | "youtubeVideo";

export type AttachmentKind = "image" | "video" | "document" | "file";

export interface LocalAsset {
  id?: string | null;
  slot: AttachmentSlot;
  kind: AttachmentKind;
  chunkIndex?: number;
  name: string;
  mimeType: string;
  size: number;
  sizeLabel?: string;
  hasData?: boolean;
  driveId?: string | null;
  localPath?: string | null;
  localBound?: boolean;
  resolved?: boolean;
  externalUrl?: string | null;
  youtubeId?: string | null;
  url?: string;
  tempId?: string | null;
  previewUrl?: string | null;
  thumbUrl?: string | null;
  docxUrl?: string | null;
  docxPagesUrl?: string | null;
  /** Источник вложения, если он был конвертирован (например, «docx»). */
  convertedFrom?: string | null;
}

export interface AttachmentObject {
  id?: string;
  mimeType?: string;
  displayName?: string;
  data?: string;
  localPath?: string;
  _localAsset?: LocalAsset;
  [key: string]: unknown;
}

export interface Part {
  text?: string;
  thought?: boolean;
  thoughtSignature?: string;
  [key: string]: unknown;
}

export interface ExecutableCode {
  language?: string;
  code?: string;
}

export interface CodeExecutionResult {
  outcome?: string;
  output?: string;
}

export interface GroundingChunk {
  web?: {
    uri?: string;
    title?: string;
    /** Расширение LAS (Gemini игнорирует): данные для ховер-тултипа источника. */
    domain?: string;
    snippet?: string;
    author?: string;
    publishedDate?: string;
  };
  [key: string]: unknown;
}

export interface GroundingSupport {
  segment?: { text?: string };
  groundingChunkIndices?: number[];
  [key: string]: unknown;
}

/** Нативный GAS groundingMetadata ответа модели (Шаг 5: web search / grounding). */
export interface GroundingMetadata {
  webSearchQueries?: string[];
  groundingChunks?: GroundingChunk[];
  groundingSupports?: GroundingSupport[];
  /** Расширение LAS: медиа-карточки (videos/images) для галереи над ответом. */
  media?: SearchMedia;
  /** Расширение LAS: витрина «Вайб-шопинг» — карточки товаров над ответом. */
  products?: ProductCard[];
  /** Расширение LAS: сайт запросил капчу — кнопка «открыть профиль браузера». */
  captcha_required?: boolean;
  [key: string]: unknown;
}

export interface Chunk {
  text?: string;
  role: Role;
  tokenCount?: number;
  createTime?: string;
  isThought?: boolean;
  thinkingBudget?: number;
  finishReason?: string;
  parts?: Part[];
  driveImage?: AttachmentObject;
  inlineImage?: AttachmentObject;
  driveDocument?: AttachmentObject;
  inlineFile?: AttachmentObject;
  driveVideo?: AttachmentObject;
  youtubeVideo?: AttachmentObject;
  executableCode?: ExecutableCode;
  codeExecutionResult?: CodeExecutionResult;
  errorMessage?: string;
  grounding?: unknown;
  groundingMetadata?: GroundingMetadata | null;
  citations?: unknown[];
  /** Шаг 7.2: запуски Python-песочницы этого ответа (пишет бэкенд, см. make_generated_chunks). */
  pythonRuns?: PythonRun[];
  /** CLI-агент (Харнес): запуски внешнего агента этого ответа (пишет бэкенд). */
  harnessRuns?: HarnessRun[];
  /** Этап 2: чанк сохранён при мягком прерывании (steer) — бейдж «↳ Перебито». */
  steered?: boolean;
  /** Компактная управляющая плашка steering: вместо пузыря «Вы» рисуем
   *  строчную строку-разделитель «↳ Направление: {steerLabel}» / «▶ {steerLabel}». */
  isSteer?: boolean;
  /** Короткая метка управляющей плашки (бэкенд: steer_chat / resume). */
  steerLabel?: string;
  /** Тип плашки: "steer" (чипс/инструкция) | "resume" (продолжение из мыслей). */
  steerKind?: string;
  /** Этап 2: мини-обсуждение «Обсудить в мыслях» (Thinking Thread). */
  thinkingThread?: ThinkingThread | null;
  [key: string]: unknown;
}

/** Этап 2: сообщение мини-обсуждения внутри блока мыслей. */
export interface ThinkingThreadMessage {
  role: "user" | "model";
  text: string;
  createTime?: string;
}

/** Этап 2: трейл мини-обсуждения в мыслях (необязательное поле модельного чанка). */
export interface ThinkingThread {
  messages: ThinkingThreadMessage[];
  updatedAt?: string;
  /** Пользователь нажал «▶ Продолжить основную задачу». */
  resumed?: boolean;
}

export interface RunSettings {
  temperature?: number;
  model?: string;
  topP?: number;
  topK?: number;
  maxOutputTokens?: number;
  thinkingLevel?: string;
  localApi?: Partial<LocalApiSettings>;
  [key: string]: unknown;
}

export interface GasChat {
  runSettings?: RunSettings;
  systemInstruction?: { text?: string; [key: string]: unknown };
  chunkedPrompt?: {
    chunks?: Chunk[];
    pendingInputs?: unknown[];
    [key: string]: unknown;
  };
  [key: string]: unknown;
}

export interface ChatSummary {
  id: string;
  title: string;
  preview: string;
  model: string;
  messageCount: number;
  thoughtCount: number;
  attachmentCount: number;
  gasTokens: number;
  systemChars: number;
  createdAt?: string | null;
  updatedAt: string;
  size: number;
}

export interface ChatDocument {
  id: string;
  title: string;
  revision: string;
  summary: ChatSummary;
  chat: GasChat;
  /** Ключи (createTime ответа) снимков запроса в data/chat_meta/. */
  requestKeys?: string[];
  /** Live-трассировка последнего запроса этого чата (ключ = answerKey снимка). */
  trace?: TraceSnapshot;
  /** Инлайн-снапшот инспектора инкогнито-чата (живёт только в памяти вкладки). */
  snapshot?: RequestSnapshot | null;
}

export interface RequestBlock {
  key: string;
  label: string;
  tokens: number;
  chars: number;
  text: string;
}

export interface RequestSource {
  title?: string;
  url?: string;
  domain?: string;
  tokens?: number;
}

export interface RequestSearchRound {
  round: number;
  queries: string[];
  found: number;
  totalSources: number;
}

export interface TraceBlock {
  key: string;
  label: string;
  tokens: number;
  chars: number;
  text: string;
  truncated?: boolean;
}

export interface TraceQueryResult {
  query: string;
  status: "ok" | "fallback" | "error";
  provider?: string;
  error?: string;
  attempts?: number;
}

export interface TraceSourceLink {
  title?: string;
  url?: string;
  domain?: string;
  tokens?: number;
  chars?: number;
}

/** Найденный RAG-чанк памяти (шаг ``memory_search``): чат, дата, релевантность, текст. */
export interface TraceMemorySource {
  chatTitle: string;
  frameIndex: number;
  date?: string;
  score: number;
  rerankScore?: number;
  vectorScore?: number;
  statusLabel?: string;
  tokens?: number;
  snippet?: string;
}

/** Шаг live-трассировки запроса (SSE trace_step), сохраняется и в снимке. */
export interface TraceStep {
  name:
    | "context_built"
    | "compaction_applied"
    | "compaction_guard"
    | "memory_search"
    | "search_round_start"
    | "search_round_decision"
    | "search_query_result"
    | "search_result"
    | "search_error"
    | "prompt_ready"
    | "python_ready"
    | "python_run"
    | "harness_ready"
    | "harness_run";
  title: string;
  at?: string;
  round?: number;
  queries?: string[] | TraceQueryResult[];
  reason?: string;
  /** Полный блок размышлений модели (reasoning_content / <think>…) для шагов Deep Research. */
  thought?: string;
  found?: number;
  totalSources?: number;
  error?: string;
  tokens?: number;
  blocks?: TraceBlock[];
  sources?: TraceSourceLink[];
  memorySources?: TraceMemorySource[];
  note?: string;
  /** Номер попытки запуска (python_run / harness_run) — связывает живой лог. */
  attempt?: number;
  /** Длительность запуска в мс (есть только у завершённых шагов). */
  durationMs?: number;
  /** Короткое описание шага (python_ready / harness_ready). */
  detail?: string;
  /** Рабочая папка запуска CLI-агента. */
  workspace?: string;
  /** ТЗ, переданное CLI-агенту (шаг «Запуск CLI-агента»). */
  prompt?: string;
  /** Лог вывода CLI-агента: накапливается вживую во время стриминга
   *  stream_harness и полный итоговый — на шаге «…завершился». */
  output?: string;
  /** Python-песочница: код скрипта и его stdout/stderr. */
  code?: string;
  stdout?: string;
  stderr?: string;
  /** Python-песочница: число перехваченных PNG-графиков и изменённые файлы. */
  charts?: number;
  files?: string[];
}

export interface RequestSnapshot {
  answerKey: string;
  chatId: string;
  chatTitle: string;
  model: string;
  startedAt?: string;
  finishedAt?: string;
  createdAt?: string;
  usage?: {
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
  } | null;
  search: {
    mode: string;
    queries: string[];
    sources: RequestSource[];
    rounds?: RequestSearchRound[];
    error?: string;
  };
  blocks: RequestBlock[];
  totalTokens: number;
  traceSteps?: TraceStep[];
  messages: Array<{ role: string; content: unknown }>;
}

export type ThinkingLevel = "NONE" | "LOW" | "MEDIUM" | "HIGH" | "EXTRA_HIGH";

export type SearchMode = "auto" | "always" | "deep";

/** «Вайб-шопинг»: режим витрины — «Выкл» (товарный поиск не запускается даже
 *  при включённом веб-поиске) / «Авто» (по покупко-продажному запросу) /
 *  «Включён» (всегда). */
export type ShopMode = "off" | "auto" | "on";

/** «Вайб-шопинг»: фильтр площадок — ритейл с гарантией / маркетплейсы / везде. */
export type ShopScope = "retail" | "marketplaces" | "all";

/** Шаг 7.2: режим Python-песочницы (эфемерный, как useGlobalMemory, в JSON чата не пишется). */
export type PythonMode = "auto" | "always" | "off";

/** Файл, созданный/изменённый скриптом в песочнице (скачивание через /api/sandbox/{chatId}/{name}). */
export interface SandboxOutputFile {
  name: string;
  size?: number;
  url?: string;
}

/** Один запуск Python-скрипта из pythonRuns (События SSE python_start/python_result, Шаг 7.1). */
export interface PythonRun {
  attempt: number;
  code: string;
  success: boolean;
  stdout: string;
  stderr: string;
  durationMs: number;
  /** base64 PNG-графики (plt.show() → __chart_NNN.png). */
  images: string[];
  outputFiles: SandboxOutputFile[];
  timedOut?: boolean;
  /** Живой статус генерации: true — код уже виден, результат ещё не пришёл. */
  running?: boolean;
}

export type SearchProvider = "searxng_crawl" | "ddgs" | "searxng" | "brave" | "tavily";

/** Стильverbosity ответа модели («По делу» / «1–3 фразы» / «Подробно»). */
export type ResponseVerbosity = "concise" | "brief" | "detailed";

export interface LocalApiSettings {
  baseUrl: string;
  model: string;
  reasoningMode: boolean;
  thinkingLevel: ThinkingLevel;
  temperature: number;
  maxOutputTokens: number;
  topP: number;
  sendAttachments: boolean;
  contextWindow: number;
  urlContext: boolean;
  searchEnabled: boolean;
  searchMode: SearchMode;
  responseVerbosity: ResponseVerbosity;
  /** «Чистый русский» (по умолчанию true): системная директива бэкенда —
   *  без CJK-иероглифов и случайных англицизмов в русских ответах. */
  cleanRussian: boolean;
  /** «Режим Диагноста» (по умолчанию false): системная директива бэкенда —
   *  при описании проблемы/ошибки без ключевых вводных модель сначала задаёт
   *  2–3 гипотезы и 3–4 диагностических вопроса. Работает и без веб-поиска
   *  (при включённом поиске диагностика и так входит в выдержки поиска). */
  diagnosticMode: boolean;
}

export interface AppSettings extends LocalApiSettings {
  apiKey?: string;
  hasApiKey?: boolean;
  searchProvider?: SearchProvider;
  searxngUrl?: string;
  braveApiKey?: string;
  tavilyApiKey?: string;
  hasBraveApiKey?: boolean;
  hasTavilyApiKey?: boolean;
  /** «Вайб-шопинг»: режим витрины товаров («Авто» / «Включён»). */
  vibeShoppingMode?: ShopMode;
  /** «Вайб-шопинг»: фильтр площадок (ритейл / маркетплейсы / везде). */
  shopScope?: ShopScope;
  /** «Вайб-шопинг»: город / ПВЗ для витрины (по умолчанию «Тольятти»). */
  shopCity?: string;
  /** Сетевой доступ: сервер слушает 0.0.0.0:8000 (применяется после перезапуска). */
  networkAccessEnabled?: boolean;
  /** PIN задан (сам PIN наружу не отдаётся). */
  hasNetworkPin?: boolean;
}

/** Пресет CLI-агента (Харнес): готовая команда или произвольная своя. */
export type HarnessPreset = "opencode" | "claude" | "gemini" | "custom";

/** Настройки CLI-агента (Харнес). Доступны строго локальному ПК или
 *  доверенному устройству: отдельный /api/settings/harness, в общем
 *  /api/settings эти ключи не отдаются. */
export interface HarnessSettings {
  harnessPreset: HarnessPreset;
  harnessCustomCmd: string;
  harnessShowTerminal: boolean;
}

/** GET /api/auth/status — состояние PIN-доступа для нелокальных клиентов. */
export interface AuthStatus {
  isLocal: boolean;
  pinRequired: boolean;
  authenticated: boolean;
  networkAccessEnabled: boolean;
  hasPin: boolean;
  /** Локальный ПК всегда доверенный; устройство — если его deviceId в списке. */
  isTrusted: boolean;
  /** Версия сессии: растёт при смене PIN (старые cookie недействительны). */
  pinEpoch: number;
  /** deviceId клиента (localStorage, заголовок X-Device-Id). */
  deviceId?: string;
}

/** Запись журнала устройств (GET /api/auth/devices). */
export interface DeviceRecord {
  deviceId: string;
  ip: string;
  userAgent: string;
  name: string;
  lastLogin: string;
  trusted: boolean;
  isLocal: boolean;
  /** Текущее активное устройство (строго по совпадению deviceId с запросом):
   *  бейдж «этот ПК» и запрет удаления. Старые дубли 127.0.0.1 получают false. */
  isCurrent?: boolean;
}

export interface SystemPreset {
  id: string;
  title: string;
  text: string;
  updatedAt: string;
}

export interface ModelInfo {
  id: string;
  name: string;
  ownedBy?: string;
  contextLength?: number | null;
  /** Динамические уровни мышления модели: "off"|"low"|"medium"|"high"|"xhigh".
   *  Пустой массив — модель без поддержки reasoning (бэкенд model_thinking_profile). */
  thinkingLevels?: string[];
  /** Нативная поддержка reasoning_effort="xhigh" (семейство Qwen4). */
  nativeXhigh?: boolean;
}

export interface TokenStats {
  total: number;
  system: number;
  messages: number;
  attachments: number;
  images: number;
  files: number;
  attachmentText?: number;
  urls?: number;
  urlItems?: Array<{ url: string; title?: string; tokens: number }>;
  thoughts: number;
  approximate: boolean;
  tokenizer?: string;
  // Шаг 6.1А/6.1Б: активный срез против всего файла (файлы GAS бывают 400–900K
  // токенов, но в запрос уходит только активный хвост + компакт + закреплённые)
  context?: number;
  percent?: number;
  byTurn?: unknown[];
  largest?: unknown[];
  oversized?: unknown[];
  archiveTokens?: number;
  activeTokens?: number;
  isCompacted?: boolean;
  pinnedCount?: number;
  compactionMode?: "full" | "compacted" | "guard";
  savedTokens?: number;
}

// Память чата (compact_v1) — см. backend/app/compaction_service.py
export interface CompactionRecord {
  exists: boolean;
  version: number;
  summary: string;
  agreements: string[];
  styleAndRules: string;
  pinnedIndices: number[];
  compactedUntilIndex: number;
  originalTokens: number;
  compactedTokens: number;
  updatedAt: string | null;
}

export interface UrlContextItem {
  url: string;
  urlId: string;
  domain: string;
  title: string;
  cached: boolean;
  tokens: number;
  truncated?: boolean;
  excluded: boolean;
}

// YouTube/Shorts (этап 4): ответы /api/youtube/*
export type YoutubeTranscriptMode = "auto" | "whisper" | "diarize";

export interface YoutubeMeta {
  videoId: string;
  url: string;
  title: string;
  channel?: string | null;
  duration?: number | null;
  durationLabel?: string | null;
  isShort?: boolean;
  thumbnail?: string | null;
  viewCount?: number | null;
  uploadDate?: string | null;
  fetchedAt?: string;
  /** Путь к локальному thumb.jpg (`/api/youtube/{id}/thumb`), если превью скачано. */
  thumbUrl?: string | null;
}

export interface YoutubeTranscript {
  mode: YoutubeTranscriptMode;
  source?: string | null;
  sourceNote?: string | null;
  model?: string | null;
  language?: string | null;
  duration?: number | null;
  /** Фрагмент ролика, для которого построен транскрипт (null — весь ролик). */
  rangeStart?: number | null;
  rangeEnd?: number | null;
  tokenCount: number;
  createdAt?: string;
  segmentsCount?: number;
  preview?: string;
  textLength?: number;
}

export interface YoutubeFrame {
  id: string;
  timestamp_sec: number;
  timecode: string;
  source: "auto" | "manual";
  filename: string;
  tokens: number;
  width?: number;
  height?: number;
  bytes?: number;
  createdAt?: string;
}

export interface YoutubeVideo {
  videoId: string;
  meta: YoutubeMeta | null;
  /** Полный транскрипт из GET содержит text/segments — в store они вырезаются. */
  transcript: (YoutubeTranscript & { text?: string; segments?: unknown[] }) | null;
  thumbUrl: string | null;
  frames: YoutubeFrame[];
  framesTokenCount: number | null;
  /** Параметры последней нарезки: интервал и фактический шаг (null — весь ролик). */
  framesRangeStart?: number | null;
  framesRangeEnd?: number | null;
  framesEffectiveInterval?: number | null;
}

export interface UploadedAsset {
  tempId: string;
  name: string;
  mimeType: string;
  size: number;
  sizeLabel: string;
  previewUrl: string;
  thumbUrl?: string | null;
  convertedFrom?: string;
  originalSize?: number;
  /** sha1 сайдкея в `data/attachments` (для `.docx`). */
  assetId?: string | null;
  docxUrl?: string | null;
  docxPagesUrl?: string | null;
}

export interface ChatListResponse {
  chats: ChatSummary[];
  total: number;
  folder: string;
}

export interface SettingsResponse {
  settings: AppSettings;
  chatDir: string;
}

export interface GenerateStartEvent {
  type: "start";
  startedAt: string;
  removedCount: number;
  messages: number;
  model: string;
  reasoningMode: boolean;
  thinkingLevel?: string;
  searchEnabled?: boolean;
  searchMode?: SearchMode;
}

export interface SearchSourceEvent {
  title: string;
  url: string;
  domain: string;
  tokens?: number;
  /** Сниппет (до ~240 симв.) — для ховер-тултипа у сноски [N]. */
  snippet?: string;
  /** Автор/канал источника (YouTube, новостные сайты). */
  author?: string;
  /** Дата публикации источника. */
  publishedDate?: string;
}

export interface SearchStartEvent {
  type: "search_start";
  mode: SearchMode;
  round: number;
  maxRounds: number;
}

export interface SearchRoundEvent {
  type: "search_round";
  round: number;
  queries: string[];
  found: number;
  totalSources: number;
}

/** Медиа-карточка из категорий videos / images SearXNG (для фронтенда). */
export interface SearchMediaCard {
  title: string;
  url: string;
  category: "videos" | "images";
  /** Превью из ответа SearXNG (img_src / thumbnail_src). */
  thumbnail?: string;
  /** Полноразмерные изображения из media.images Crawl4AI. */
  images?: string[];
  /** Канал/автор видео (SearXNG author/channel). */
  author?: string;
  /** Дата публикации видео. */
  publishedDate?: string;
  /** Длительность видео (секунды или «mm:ss»). */
  duration?: string;
}

/** Медиа-блок события search_done: {"videos": [...], "images": [...]}. */
export interface SearchMedia {
  videos?: SearchMediaCard[];
  images?: SearchMediaCard[];
}

/** Карточка товара «Вайб-шопинг» (JSON-LD/OpenGraph страницы площадки). */
export interface ProductCard {
  title: string;
  url: string;
  /** Цена в рублях (число; форматирует фронт: «27 189 ₽»). */
  price?: number;
  /** Главное фото товара (без логотипов/иконок). */
  image?: string;
  /** Чистый домен площадки: dns-shop.ru, wildberries.ru… */
  marketplace?: string;
  /** Продавец из offers.seller (если площадка раскрывает). */
  sellerName?: string;
  /** «Офиц. магазин / Ритейл» | «Офиц. магазин» | «Сторонний продавец». */
  sellerBadge?: string;
  rating?: number;
  reviewsCount?: number;
  inStock?: boolean;
  deliveryInfo?: string;
  /** До 5 отзывов с датами (author/rating/text/date). */
  reviewsSample?: Array<{
    author?: string;
    rating?: number;
    text?: string;
    date?: string;
  }>;
  /** Характеристики из таблицы страницы (если извлечены): «имя — значение». */
  specs?: Array<{ name: string; value: string }>;
  /** Предупреждение о продавце/отзывах (детектор бэкенда): строки через «\n». */
  warning?: string;
}

export interface SearchDoneEvent {
  type: "search_done";
  round: number;
  queries: string[];
  sources: SearchSourceEvent[];
  /** Медиа-карточки, если запрос касался видео/стримов/обзоров/музыки/картинок. */
  media?: SearchMedia;
  /** Витрина «Вайб-шопинг»: карточки товаров над ответом модели. */
  products?: ProductCard[];
  /** Сайт упёрся в капчу/антибот: фронт предлагает открыть профиль браузера. */
  captcha_required?: boolean;
}

export interface SearchErrorEvent {
  type: "search_error";
  message: string;
}

export interface TraceStepEvent extends TraceStep {
  type: "trace_step";
}

/** Шаг 7.2: модель прислала <python>-блок, код отправлен в песочницу (код уже виден в UI). */
export interface PythonStartEvent {
  type: "python_start";
  attempt: number;
  maxAttempts: number;
  code: string;
}

/** Шаг 7.2: завершение запуска — вывод/графики/файлы того же запуска. */
export interface PythonResultEvent extends PythonRun {
  type: "python_result";
}

/** CLI-агент (Харнес): один запуск внешнего агента в рабочей папке
 *  (События SSE harness_start/harness_log/harness_result). */
export interface HarnessRun {
  attempt: number;
  preset: string;
  workspace: string;
  /** Подробное ТЗ, которое модель делегировала агенту. */
  prompt: string;
  success: boolean;
  /** Прерван пользователем (steer). */
  cancelled?: boolean;
  error: string;
  /** Хвост вывода агента (stdout+stderr). */
  output: string;
  durationMs: number;
  startedAt?: string;
  finishedAt?: string;
  /** Живой статус генерации: true — запуск идёт, лог ещё пишется. */
  running?: boolean;
  /** Обнаруженный session_id opencode этого запуска (событие harness_session /
   *  поле harness_result): нужен для steering «Вклиниться в агента». */
  sessionId?: string | null;
}

/** CLI-агент готов к работе (инструкция <harness_agent> добавлена в запрос). */
export interface HarnessReadyEvent {
  type: "harness_ready";
  preset: string;
  workspace: string;
}

/** Модель прислала <harness>-блок, ТЗ отправлено CLI-агенту. */
export interface HarnessStartEvent {
  type: "harness_start";
  attempt: number;
  maxAttempts: number;
  preset: string;
  workspace: string;
  prompt: string;
}

/** Строка живого вывода CLI-агента (stdout+stderr по мере появления). */
export interface HarnessLogEvent {
  type: "harness_log";
  attempt: number;
  line: string;
}

/** Обнаруженный session_id opencode запуска (для «Вклиниться в агента»). */
export interface HarnessSessionEvent {
  type: "harness_session";
  attempt: number;
  sessionId: string;
}

/** Завершение запуска CLI-агента — итоговый хвост вывода того же запуска. */
export interface HarnessResultEvent extends HarnessRun {
  type: "harness_result";
}

export interface GenerateDeltaEvent {
  type: "reasoning_delta" | "content_delta";
  text: string;
}

export interface GenerateDoneEvent {
  type: "done";
  /** Новый id, если бэкенд авто-переименовал черновик после первого сообщения. */
  id?: string;
  chat: GasChat;
  summary: ChatSummary;
  revision: string;
  title: string;
  requestKeys?: string[];
  removedCount: number;
  finishReason: string;
  usage?: {
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
  } | null;
  maxTokens?: number;
  warning?: string | null;
  /** Инкогнито: снимок инспектора, построенный в памяти бэкенда (на диск не пишется). */
  snapshot?: RequestSnapshot | null;
}

export interface GenerateErrorEvent {
  type: "error";
  message: string;
}

/** Мягкое прерывание (steering): частичный результат сохранён, поток закрыт. */
export interface GenerateSteeredEvent {
  type: "steered";
  saved: boolean;
}

export type GenerateEvent =
  | GenerateStartEvent
  | GenerateDeltaEvent
  | GenerateDoneEvent
  | GenerateErrorEvent
  | GenerateSteeredEvent
  | SearchStartEvent
  | SearchRoundEvent
  | SearchDoneEvent
  | SearchErrorEvent
  | TraceStepEvent
  | PythonStartEvent
  | PythonResultEvent
  | HarnessReadyEvent
  | HarnessStartEvent
  | HarnessLogEvent
  | HarnessSessionEvent
  | HarnessResultEvent;

/** События SSE steering-потока «Вклиниться в агента» (POST /harness-steer). */
export type HarnessSteerEvent =
  | { type: "steer_start"; sessionId: string }
  | { type: "steer_log"; line: string }
  | { type: "steer_done"; success: boolean; sessionId: string }
  | { type: "error"; message: string };

export interface DisplayTurn {
  id: string;
  kind: "user" | "model";
  startIndex: number;
  mainIndex: number;
  endIndex: number;
  thoughtIndices: number[];
  chunks: Array<{ chunk: Chunk; index: number }>;
  thoughts: Array<{ chunk: Chunk; index: number }>;
  attachments: Array<{
    obj: AttachmentObject;
    index: number;
    slot: AttachmentSlot;
    meta: LocalAsset;
  }>;
  text: string;
  timestamp?: string;
}

export interface PendingAttachment {
  upload: UploadedAsset;
  kind: "image" | "file";
  slot: "inlineImage" | "inlineFile";
}

export interface SearchProgress {
  mode: SearchMode;
  phase: "start" | "round" | "done" | "error";
  round: number;
  maxRounds: number;
  queries: string[];
  sources: SearchSourceEvent[];
  totalSources: number;
  /** Медиа-карточки (videos / images) из события search_done. */
  media?: SearchMedia;
  /** Карточки товаров «Вайб-шопинг» из события search_done. */
  products?: ProductCard[];
  /** Капча/антибот на странице товара (кнопка «открыть профиль браузера»). */
  captchaRequired?: boolean;
  message?: string;
  /** Шаги live-трассировки, накопленные за текущую генерацию. */
  traceSteps?: TraceStep[];
}

export interface StreamingState {
  reasoning: string;
  content: string;
  startedAt: number;
  model: string;
  cutoffIndex: number;
  removedCount: number;
  search: SearchProgress | null;
  /** Шаг 7.2: живые запуски Python-песочницы текущей генерации (python_start/python_result). */
  pythonRuns: PythonRun[];
  /** CLI-агент (Харнес): живые запуски текущего генерирования (harness_start/harness_log/harness_result). */
  harnessRuns: HarnessRun[];
  /** Этап 2: веб-поиск реально включён в текущем запуске (из события start). */
  searchEnabled: boolean;
}

export type TraceSnapshot = { key: string; steps: TraceStep[] };

/** Шаг 8.1: привязанная рабочая папка ПК для Python-инструмента (снимок из бэкенда). */
export interface WorkspaceInfo {
  dir: string;
  exists: boolean;
  fileCount: number;
  fileNames: string[];
  backupCount: number;
  updatedAt: string | null;
}
