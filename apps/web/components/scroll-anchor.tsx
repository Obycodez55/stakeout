"use client";

import { Component, type ReactNode, type RefObject } from "react";

interface Props {
  listRef: RefObject<HTMLDivElement | null>;
  children: ReactNode;
}

type Anchor = { element: Element; top: number } | null;

export const scrolledPast = (list: Element) => list.getBoundingClientRect().top < 0;

// A class, because only getSnapshotBeforeUpdate can measure the page just before React changes it.
export class ScrollAnchor extends Component<Props> {
  getSnapshotBeforeUpdate(): Anchor {
    const list = this.props.listRef.current;
    if (!list || !scrolledPast(list)) return null;
    const element = [...list.querySelectorAll("[data-moment-id]")].find(
      (card) => card.getBoundingClientRect().bottom > 0,
    );
    return element ? { element, top: element.getBoundingClientRect().top } : null;
  }

  componentDidUpdate(_: Props, __: unknown, anchor: Anchor) {
    if (!anchor?.element.isConnected) return;
    const moved = anchor.element.getBoundingClientRect().top - anchor.top;
    if (moved) window.scrollBy(0, moved);
  }

  render() {
    return <div ref={this.props.listRef}>{this.props.children}</div>;
  }
}
