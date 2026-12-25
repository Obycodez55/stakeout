/** The data of a request, or an error that says why there isn't any. */
export async function unwrap<T>(
  request: Promise<{ data?: T; error?: unknown }>,
  failed: string,
  refused = failed,
): Promise<T> {
  const { data, error } = await request.catch(() => {
    throw new Error(failed);
  });
  if (!data) throw new Error(errorMessage(error, refused));
  return data;
}

export function errorMessage(error: unknown, fallback = "Something went wrong."): string {
  const message = (error as { error?: { message?: unknown } } | undefined)?.error?.message;
  return typeof message === "string" ? message : fallback;
}
