import type { EventCard } from "@/lib/types";
import { CREDIBILITY, EVENT_TYPES, SURPRISE_SOURCE, signed, taipeiTime } from "@/lib/format";

export default function EventMeta({ event }: { event: EventCard }) {
  return (
    <div className="meta">
      <span className="tag">{EVENT_TYPES[event.event_type] ?? event.event_type}</span>
      <span>{taipeiTime(event.first_seen_at)}</span>
      <span title="和市場事前預期的差距，−2 到 +2">
        意外程度 {signed(event.surprise, 1)}（{SURPRISE_SOURCE[event.surprise_source]}）
      </span>
      <span>可信度 {CREDIBILITY[event.credibility]}</span>
      <span title="1 = 首發；同一事件的追蹤報導遞減">新穎度 {event.novelty.toFixed(2)}</span>
      {event.article_count > 1 && <span>{event.article_count} 則報導</span>}
    </div>
  );
}
