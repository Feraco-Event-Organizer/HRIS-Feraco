"use client";

import { useRef } from "react";
import { buttonVariants } from "@/components/ui/button";
import { Icons } from "@/components/icons";
import { cn } from "@/lib/utils";
import {
  ANNOUNCEMENT_ATTACHMENT_ACCEPT,
  ANNOUNCEMENT_MAX_ATTACHMENT_MB,
  ANNOUNCEMENT_MAX_ATTACHMENTS,
  attachmentHref,
  formatFileSize,
  type AnnouncementAttachment,
} from "@/lib/announcements";

const ALLOWED_EXTENSIONS = ANNOUNCEMENT_ATTACHMENT_ACCEPT.split(",");

/** Client-side pre-check (the backend re-validates type, content and size). */
export function checkAttachmentFile(file: File): string | null {
  const name = file.name.toLowerCase();
  if (!ALLOWED_EXTENSIONS.some((ext) => name.endsWith(ext))) {
    return `${file.name}: format harus PDF, gambar, Word, Excel, atau PowerPoint.`;
  }
  if (file.size > ANNOUNCEMENT_MAX_ATTACHMENT_MB * 1024 * 1024) {
    return `${file.name} melebihi batas ${ANNOUNCEMENT_MAX_ATTACHMENT_MB} MB.`;
  }
  return null;
}

/**
 * HR form field: files already attached (removal is staged until Simpan) and
 * new files waiting to be uploaded on save.
 */
export function AnnouncementAttachmentsField({
  existing,
  pending,
  onAdd,
  onRemoveExisting,
  onRemovePending,
  disabled,
}: {
  existing: AnnouncementAttachment[];
  pending: File[];
  onAdd: (files: File[]) => void;
  onRemoveExisting: (id: number) => void;
  onRemovePending: (index: number) => void;
  disabled?: boolean;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const total = existing.length + pending.length;
  const full = total >= ANNOUNCEMENT_MAX_ATTACHMENTS;

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between gap-3">
        <div>
          <p className="text-sm font-medium">Lampiran</p>
          <p className="text-muted-foreground text-xs">
            Opsional. Maks {ANNOUNCEMENT_MAX_ATTACHMENTS} file,{" "}
            {ANNOUNCEMENT_MAX_ATTACHMENT_MB} MB per file (PDF, gambar, Word,
            Excel, PowerPoint).
          </p>
        </div>
        <button
          type="button"
          onClick={() => inputRef.current?.click()}
          disabled={disabled || full}
          className={cn(
            buttonVariants({ variant: "outline", size: "sm" }),
            "shrink-0",
          )}
        >
          <Icons.paperclip className="size-4" aria-hidden="true" />
          Lampirkan file
        </button>
        <input
          ref={inputRef}
          type="file"
          multiple
          accept={ANNOUNCEMENT_ATTACHMENT_ACCEPT}
          className="hidden"
          tabIndex={-1}
          aria-hidden="true"
          onChange={(e) => {
            const files = Array.from(e.target.files ?? []);
            e.target.value = ""; // allow picking the same file again after removing it
            if (files.length) onAdd(files);
          }}
        />
      </div>
      {total > 0 && (
        <ul className="divide-y rounded-lg border">
          {existing.map((a) => (
            <AttachmentRow
              key={`e-${a.id}`}
              name={a.file_name}
              size={a.size}
              href={attachmentHref(a)}
              onRemove={() => onRemoveExisting(a.id)}
              disabled={disabled}
            />
          ))}
          {pending.map((f, i) => (
            <AttachmentRow
              key={`p-${i}-${f.name}`}
              name={f.name}
              size={f.size}
              note="Diunggah saat disimpan"
              onRemove={() => onRemovePending(i)}
              disabled={disabled}
            />
          ))}
        </ul>
      )}
    </div>
  );
}

function AttachmentRow({
  name,
  size,
  href,
  note,
  onRemove,
  disabled,
}: {
  name: string;
  size: number;
  href?: string;
  note?: string;
  onRemove: () => void;
  disabled?: boolean;
}) {
  return (
    <li className="flex items-center gap-2.5 px-3 py-2">
      <Icons.paperclip
        className="text-muted-foreground size-4 shrink-0"
        aria-hidden="true"
      />
      <span className="min-w-0 flex-1">
        {href ? (
          <a
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            className="block truncate text-sm hover:underline"
          >
            {name}
          </a>
        ) : (
          <span className="block truncate text-sm">{name}</span>
        )}
        <span className="text-muted-foreground block text-xs">
          {formatFileSize(size)}
          {note ? ` · ${note}` : ""}
        </span>
      </span>
      <button
        type="button"
        onClick={onRemove}
        disabled={disabled}
        className={buttonVariants({ variant: "ghost", size: "icon-sm" })}
        aria-label={`Hapus lampiran ${name}`}
        title="Hapus lampiran"
      >
        <Icons.close className="size-4" aria-hidden="true" />
      </button>
    </li>
  );
}

/** Read-only list for the employee feed: each file opens in a new tab. */
export function AnnouncementAttachmentLinks({
  attachments,
  className,
}: {
  attachments: AnnouncementAttachment[];
  className?: string;
}) {
  if (attachments.length === 0) return null;
  return (
    <ul
      className={cn("flex flex-col gap-1.5", className)}
      aria-label="Lampiran"
    >
      {attachments.map((a) => (
        <li key={a.id}>
          <a
            href={attachmentHref(a)}
            target="_blank"
            rel="noopener noreferrer"
            className="hover:bg-muted inline-flex max-w-full items-center gap-2 rounded-lg border px-3 py-2 text-sm transition-colors"
          >
            <Icons.paperclip
              className="text-muted-foreground size-4 shrink-0"
              aria-hidden="true"
            />
            <span className="truncate font-medium">{a.file_name}</span>
            <span className="text-muted-foreground shrink-0 text-xs">
              {formatFileSize(a.size)}
            </span>
          </a>
        </li>
      ))}
    </ul>
  );
}
