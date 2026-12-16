export function errorMessage(error: unknown, fallback = "Something went wrong."): string {
  const message = (error as { error?: { message?: unknown } } | undefined)?.error?.message;
  return typeof message === "string" ? message : fallback;
}
