import { useMemo, useState } from "react";
import { Button, message } from "antd";
import { Check, ImagePlus, RotateCcw, Users } from "lucide-react";
import { useTranslation } from "react-i18next";
import { getAssetContentUrl, ingestAssetFile } from "@/api/creator/assets";
import {
  startReplicaFromTemplate,
  type ReplicaRoleBinding,
  type ReplicaRoleSlot,
} from "@/api/creator/projects";
import type { ProjectDocument } from "@/contracts/creator";

/**
 * Pre-run role binding for replica templates: one subject slot per role,
 * so the user swaps photos instead of counting 图N ordinals. Unbound roles
 * fall back to the template's own default image.
 */
export default function ReplicaRoleCard({
  projectId,
  project,
  roles,
  bindings,
  onStarted,
}: {
  projectId: string;
  project: ProjectDocument;
  roles: ReplicaRoleSlot[];
  bindings: ReplicaRoleBinding[];
  onStarted?: () => void;
}) {
  const { t } = useTranslation();
  const settings = project.settings;
  // 图N 与主体图顺序都按上传时间：map 按键名哈希存储，直接 values() 是
  // 随机顺序，和模板保存时的角色顺序对不上。
  const images = useMemo(
    () =>
      Object.values(project.assets.source_versions_by_id)
        .sort(
          (left, right) =>
            (left.created_at ?? "").localeCompare(right.created_at ?? "") ||
            left.version_id.localeCompare(right.version_id),
        )
        .filter(
          (version) =>
            version.media_kind === "image" &&
            !version.logical_asset_id.startsWith("person-") &&
            version.version_id !== (settings.replica_background ?? null),
        ),
    [project, settings.replica_background],
  );
  // Seed once per mount: the tray polls the role endpoint while the card is
  // open, and resetting on every poll would wipe the user's unsaved picks.
  const [draft, setDraft] = useState<Record<string, string>>(() =>
    Object.fromEntries(bindings.map((binding) => [binding.roleId, binding.versionId])),
  );
  const [busy, setBusy] = useState(false);
  const [starting, setStarting] = useState(false);

  const setBinding = (roleId: string, versionId: string | null) => {
    setDraft((prev) => {
      const next = { ...prev };
      if (versionId) next[roleId] = versionId;
      else delete next[roleId];
      return next;
    });
  };

  const uploadForRole = (roleId: string) => {
    const input = document.createElement("input");
    input.type = "file";
    input.accept = "image/*";
    input.onchange = () => {
      const file = input.files?.[0];
      if (!file) return;
      setBusy(true);
      void ingestAssetFile(projectId, file, "ATTACH_SOURCE", {
        notifyAgent: false,
      })
        .then((asset) => setBinding(roleId, asset.assetVersionId))
        .catch((error) => message.error((error as Error).message))
        .finally(() => setBusy(false));
    };
    input.click();
  };

  const start = async () => {
    setStarting(true);
    try {
      const payload: ReplicaRoleBinding[] = Object.entries(draft).map(
        ([roleId, versionId]) => ({ roleId, versionId }),
      );
      const result = await startReplicaFromTemplate(
        projectId,
        project.description ?? "",
        payload,
      );
      if (result.alreadyRunning) {
        message.info(t("persons.roleStarted"));
      } else {
        message.success(t("persons.roleStarted"));
      }
      onStarted?.();
    } catch (error) {
      message.error((error as Error).message);
    } finally {
      setStarting(false);
    }
  };

  return (
    <section className="mb-3 rounded-xl border border-[var(--color-accent)]/35 bg-[var(--color-bg-primary)]/70 p-2.5">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <Users className="h-3.5 w-3.5 shrink-0 text-[var(--color-accent)]" />
        <h3 className="min-w-0 truncate text-xs font-semibold text-[var(--color-text-primary)]">
          {t("persons.roleBinding")}
        </h3>
      </div>
      <p className="mt-1 text-[11px] text-[var(--color-text-tertiary)]">
        {t("persons.roleHint")}
      </p>
      <div className="mt-2 flex flex-col gap-2">
        {roles.map((role) => {
          const versionId = draft[role.roleId];
          const picked = versionId
            ? images.find((version) => version.version_id === versionId)
            : undefined;
          return (
            <div
              key={role.roleId}
              className="rounded-lg border border-[var(--color-border)] p-2"
            >
              <div className="flex items-center justify-between gap-2">
                <p className="min-w-0 truncate text-[11px] font-medium text-[var(--color-text-primary)]">
                  {role.label}
                  {role.description ? (
                    <span className="ml-1 font-normal text-[var(--color-text-tertiary)]">
                      {role.description}
                    </span>
                  ) : null}
                </p>
                <span className="shrink-0 whitespace-nowrap rounded-full bg-[var(--color-bg-secondary)] px-1.5 py-0.5 text-[10px] text-[var(--color-text-tertiary)]">
                  {picked ? picked.name : t("persons.roleDefault")}
                </span>
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-1.5">
                {images.map((version, index) => {
                  const active = versionId === version.version_id;
                  return (
                    <button
                      key={version.version_id}
                      type="button"
                      title={t("persons.replaceWithShort", {
                        ordinal: index + 1,
                        name: version.name,
                      })}
                      disabled={busy}
                      onClick={() =>
                        setBinding(role.roleId, version.version_id)
                      }
                      className={`relative rounded-md border p-0.5 transition-opacity ${
                        active
                          ? "border-[var(--color-accent)] ring-1 ring-[var(--color-accent)]"
                          : "border-[var(--color-border)] opacity-60 hover:opacity-100"
                      }`}
                    >
                      <img
                        src={getAssetContentUrl(
                          projectId,
                          version.logical_asset_id,
                          version.version_id,
                        )}
                        alt={version.name}
                        className="h-12 w-12 rounded object-cover"
                      />
                      {active && (
                        <Check
                          size={12}
                          className="absolute right-0 top-0 rounded-full bg-[var(--color-accent)] p-0.5 text-white"
                        />
                      )}
                    </button>
                  );
                })}
                <Button
                  size="small"
                  icon={<ImagePlus size={12} />}
                  disabled={busy}
                  onClick={() => uploadForRole(role.roleId)}
                >
                  {t("persons.roleUpload")}
                </Button>
                {versionId && (
                  <Button
                    size="small"
                    icon={<RotateCcw size={12} />}
                    disabled={busy}
                    onClick={() => setBinding(role.roleId, null)}
                  >
                    {t("persons.roleDefault")}
                  </Button>
                )}
              </div>
            </div>
          );
        })}
      </div>
      <div className="mt-2 flex items-center justify-end gap-2">
        {images.length === 0 && (
          <p className="mr-auto text-[11px] text-[var(--color-text-tertiary)]">
            {t("persons.roleNoImages")}
          </p>
        )}
        <Button
          size="small"
          type="primary"
          icon={<Check size={12} />}
          loading={starting}
          disabled={busy || starting}
          onClick={() => void start()}
        >
          {t("persons.roleStart")}
        </Button>
      </div>
    </section>
  );
}