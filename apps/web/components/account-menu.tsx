"use client";

import * as Menu from "@radix-ui/react-dropdown-menu";
import { CircleUserRound } from "lucide-react";
import Link from "next/link";
import { startTransition } from "react";

import { signOutHere } from "@/lib/push";

export function AccountMenu({
  email,
  signOutAction,
}: {
  email: string | null;
  signOutAction: () => Promise<void>;
}) {
  return (
    <Menu.Root>
      <Menu.Trigger aria-label="Account" className="-mr-2 cursor-pointer rounded-md p-2">
        <CircleUserRound aria-hidden className="size-6" />
      </Menu.Trigger>
      <Menu.Portal>
        <Menu.Content
          align="end"
          sideOffset={4}
          className="z-50 max-w-[calc(100vw-2rem)] min-w-48 rounded-md border bg-popover p-1 text-popover-foreground shadow-md"
        >
          {email && (
            <>
              <Menu.Label className="truncate px-2 py-1.5 text-sm text-muted-foreground">
                {email}
              </Menu.Label>
              <Menu.Separator className="my-1 h-px bg-border" />
            </>
          )}
          <Menu.Item
            asChild
            className="block cursor-pointer rounded-sm px-2 py-1.5 text-sm outline-none data-highlighted:bg-accent"
          >
            <Link href="/settings">Settings</Link>
          </Menu.Item>
          <Menu.Item
            onSelect={() => startTransition(() => signOutHere(signOutAction))}
            className="cursor-pointer rounded-sm px-2 py-1.5 text-sm outline-none data-highlighted:bg-accent"
          >
            Sign out
          </Menu.Item>
        </Menu.Content>
      </Menu.Portal>
    </Menu.Root>
  );
}
