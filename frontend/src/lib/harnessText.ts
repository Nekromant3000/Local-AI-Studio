/**
 * Вырезание сырых блоков <harness>…</harness> и <python>…</python> из текста
 * ответа модели для отображения в ленте чата.
 *
 * Подробное ТЗ и вывод CLI-агента уже показываются внутри спойлера карточки
 * «CLI-агент» (HarnessRunFrames), код Python — в карточках PythonRunFrames,
 * поэтому сырые теги в основном тексте — шум. Во время стриминга закрывающий
 * тег ещё мог не прийти: незакрытый открывающий тег вырезается вместе со всем,
 * что идёт после него, до конца строки потока. Регистр и пробелы внутри тегов
 * допускаются (как в бэкенде). `<python_sandbox>` НЕ задевается: после слова
 * «python» обязателен сразу `>`.
 */

const HARNESS_BLOCK_RE = /<\s*harness\s*>[\s\S]*?<\s*\/\s*harness\s*>/gi;
const HARNESS_UNCLOSED_RE = /<\s*harness\s*>[\s\S]*$/i;
const PYTHON_BLOCK_RE = /<\s*python\s*>[\s\S]*?<\s*\/\s*python\s*>/gi;
const PYTHON_UNCLOSED_RE = /<\s*python\s*>[\s\S]*$/i;

/** Убирает закрытые и незакрытые (стриминг) блоки <harness> из текста. */
export function stripHarnessBlocks(text: string): string {
  if (!text) return "";
  return text
    .replace(HARNESS_BLOCK_RE, "")
    .replace(HARNESS_UNCLOSED_RE, "")
    .trim();
}

/** Убирает закрытые и незакрытые (стриминг) блоки <python> из текста. */
export function stripPythonBlocks(text: string): string {
  if (!text) return "";
  return text.replace(PYTHON_BLOCK_RE, "").replace(PYTHON_UNCLOSED_RE, "");
}

/** Полный «шумовой» фильтр ленты: и <harness>, и <python> блоки. */
export function stripRawBlocks(text: string): string {
  return stripPythonBlocks(stripHarnessBlocks(text));
}