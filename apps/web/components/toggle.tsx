import { cn } from "@/lib/utils";

export function Toggle({
  label,
  checked,
  disabled,
  onChange,
}: {
  label: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className="flex min-h-11 w-full cursor-pointer items-center justify-between gap-3 text-left disabled:cursor-default disabled:opacity-50"
    >
      <span>{label}</span>
      <span
        aria-hidden
        className={cn(
          "flex h-6 w-10 shrink-0 rounded-full p-0.5 transition-colors",
          checked ? "justify-end bg-primary" : "justify-start bg-input",
        )}
      >
        <span className="size-5 rounded-full bg-background" />
      </span>
    </button>
  );
}
