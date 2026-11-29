import { Clock } from "lucide-react";
import clsx from "clsx";

interface TimeRangeFieldsProps {
  from: string;
  to: string;
  onChange: (from: string, to: string) => void;
  disabled?: boolean;
  className?: string;
}

/**
 * Компактные поля «От»/«До» для вырезания фрагмента ролика (ММ:СС, Ч:ММ:СС
 * или просто секунды). Пустое поле = границы нет: с начала / до конца ролика.
 */
export default function TimeRangeFields({
  from,
  to,
  onChange,
  disabled,
  className,
}: TimeRangeFieldsProps) {
  return (
    <span className={clsx("inline-flex items-center gap-1", className)}>
      <Clock size={11} className="flex-none text-ink-500" />
      <input
        className="field w-[62px] !py-0.5 text-center font-mono text-[11px]"
        placeholder="От"
        value={from}
        onChange={(event) => onChange(event.target.value, to)}
        disabled={disabled}
        title="Начало фрагмента: 90, 12:34 или 1:02:03. Пусто — с начала ролика"
      />
      <span className="text-[11px] text-ink-600">–</span>
      <input
        className="field w-[62px] !py-0.5 text-center font-mono text-[11px]"
        placeholder="До"
        value={to}
        onChange={(event) => onChange(from, event.target.value)}
        disabled={disabled}
        title="Конец фрагмента: 90, 12:34 или 1:02:03. Пусто — до конца ролика"
      />
    </span>
  );
}
