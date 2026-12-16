import { expect, type APIRequestContext } from "@playwright/test";

const mailpit = process.env.MAILPIT_URL ?? "http://localhost:8025";

export async function signInLink(request: APIRequestContext, email: string): Promise<string> {
  let id: string | undefined;
  await expect
    .poll(async () => {
      const found = await request.get(`${mailpit}/api/v1/search`, {
        params: { query: `to:"${email}"` },
      });
      id = (await found.json()).messages[0]?.ID;
      return id;
    })
    .toBeDefined();
  const message = await (await request.get(`${mailpit}/api/v1/message/${id}`)).json();
  return message.Text.match(/https?:\/\/\S+\/api\/auth\/callback\/\S+/)[0];
}
