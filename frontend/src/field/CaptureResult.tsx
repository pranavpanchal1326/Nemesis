import { t, type Strings } from "@/lib/i18n/strings";
import type { CompressionResult } from "@/lib/media/compress";

/** What happened to a photograph on this phone, said while the person is still
 *  standing where they could take it again (ADR-0057). */
export function CaptureResult({
  result,
  strings,
}: {
  readonly result: CompressionResult;
  readonly strings: Strings;
}) {
  return (
    <dl className="capture__result type-caption">
      <div>
        <dt>{t(strings, "field.capture.size")}</dt>
        <dd className="type-mono-data">
          {kb(result.originalBytes)} → {kb(result.bytes)}
        </dd>
      </div>
      <div>
        {/*
          §11.1 treats absent metadata as reduced trust rather than as a
          rejection, so this line is not a warning — it is the person being
          told what the city will see.
        */}
        <dt>{t(strings, "field.capture.metadata")}</dt>
        <dd>
          {t(
            strings,
            result.metadataPreserved ? "field.capture.exifKept" : "field.capture.exifGone",
          )}
        </dd>
      </div>
    </dl>
  );
}

function kb(bytes: number): string {
  return `${String(Math.max(1, Math.round(bytes / 1024)))} kB`;
}
