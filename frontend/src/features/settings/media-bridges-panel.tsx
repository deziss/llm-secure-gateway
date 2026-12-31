import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { modelsQuery } from "@/features/playground/api";
import { SettingSwitch, type SettingValues, useSaveSetting } from "./controls";
import { parseBool } from "./logic";
import { Divider } from "./parts";

type Mode = "text_only" | "always";

interface Bridge {
  prefix: "VISION" | "STT" | "TTS";
  title: string;
  description: string;
  modelLabel: string;
  modelHint: string;
  modes: Record<Mode, string>;
  extra: { key: string; label: string; hint: string; placeholder?: string; fallback?: string };
}

const BRIDGES: readonly Bridge[] = [
  {
    prefix: "VISION",
    title: "Images for text-only models",
    description:
      "A vision model reads each image and the text model gets its description, so agents can attach screenshots to a coding model that only reads text.",
    modelLabel: "Vision model",
    modelHint: "Any model that accepts images, e.g. qwen3-vl or gpt-4o-mini.",
    modes: { text_only: "Only text-only models", always: "Every request with images" },
    extra: {
      key: "VISION_BRIDGE_PROMPT",
      label: "Extra instruction",
      hint: "Added to the built-in describe-and-transcribe prompt.",
      placeholder: "e.g. Keep code indentation exactly.",
    },
  },
  {
    prefix: "STT",
    title: "Speech to text (ASR)",
    description:
      "Voice clips (input_audio parts) are transcribed by a speech model and the text model gets the transcript.",
    modelLabel: "Transcription model",
    modelHint: "Served at /v1/audio/transcriptions, e.g. whisper-1 or faster-whisper.",
    modes: { text_only: "Only models without audio input", always: "Every request with audio" },
    extra: {
      key: "STT_BRIDGE_LANGUAGE",
      label: "Language hint",
      hint: "ISO-639-1 code such as en or hi. Empty lets the model detect it.",
      placeholder: "auto",
    },
  },
  {
    prefix: "TTS",
    title: "Text to speech",
    description:
      'When a client asks for spoken output (modalities: ["audio"]) from a text model, the answer is read out by a speech model and returned as message.audio.',
    modelLabel: "Speech model",
    modelHint: "Served at /v1/audio/speech, e.g. tts-1, kokoro or piper.",
    modes: { text_only: "Only models that cannot speak", always: "Every audio request" },
    extra: {
      key: "TTS_BRIDGE_VOICE",
      label: "Default voice",
      hint: "Used when the request names no voice.",
      placeholder: "alloy",
      fallback: "alloy",
    },
  },
];

const NONE = "__none__";

/** Vision, STT and TTS bridges: helper models that let a text model take images and audio. */
export function MediaBridgesPanel({ values }: { values: SettingValues }) {
  const models = useQuery(modelsQuery);
  const names = [...new Set((models.data?.models ?? []).map((m) => m.model))].sort();
  return (
    <Panel>
      <PanelHeader
        title="Media bridges"
        description="Pair a text model with helper models for images and audio. The client keeps talking to the model it chose."
      />
      <div className="grid grid-cols-1 gap-5 p-4">
        {BRIDGES.map((b, i) => (
          <div key={b.prefix} className="grid grid-cols-1 gap-5">
            {i > 0 && <Divider />}
            <BridgeRow bridge={b} values={values} names={names} />
          </div>
        ))}
      </div>
    </Panel>
  );
}

function BridgeRow({
  bridge: b,
  values,
  names,
}: {
  bridge: Bridge;
  values: SettingValues;
  names: string[];
}) {
  const save = useSaveSetting();
  const enabledKey = `${b.prefix}_BRIDGE_ENABLED`;
  const modelKey = `${b.prefix}_BRIDGE_MODEL`;
  const modeKey = `${b.prefix}_BRIDGE_MODE`;
  const on = parseBool(values.get(enabledKey));
  const model = values.get(modelKey) ?? "";
  const mode: Mode = values.get(modeKey) === "always" ? "always" : "text_only";
  const stored = values.get(b.extra.key) ?? "";
  const [extra, setExtra] = useState(stored);
  useEffect(() => setExtra(stored), [stored]);
  const options = model && !names.includes(model) ? [model, ...names] : names;

  return (
    <div className="grid grid-cols-1 gap-4">
      <SettingSwitch
        settingKey={enabledKey}
        values={values}
        label={b.title}
        description={b.description}
        disabled={!on && !model}
        success={on ? `${b.title}: off` : `${b.title}: on`}
      />
      {!on && !model && (
        <p className="text-caption text-ink-faint">
          Pick a {b.modelLabel.toLowerCase()} to turn this on.
        </p>
      )}
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label={b.modelLabel} hint={b.modelHint}>
          {(f) => (
            <Select
              {...f}
              value={model || NONE}
              disabled={save.isPending}
              onChange={(e) => {
                const v = e.target.value === NONE ? "" : e.target.value;
                save.mutate({ key: modelKey, value: v });
                if (!v && on) save.mutate({ key: enabledKey, value: "false" });
              }}
            >
              <option value={NONE}>Not set</option>
              {options.map((n) => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label={b.extra.label} hint={b.extra.hint}>
          {(f) => (
            <Input
              {...f}
              value={extra}
              placeholder={b.extra.placeholder}
              onChange={(e) => setExtra(e.target.value)}
              onBlur={() => {
                const v = extra.trim() || (b.extra.fallback ?? "");
                if (v !== stored) save.mutate({ key: b.extra.key, value: v });
              }}
            />
          )}
        </Field>
      </div>
      <div className="grid gap-1.5">
        <span className="text-sm font-medium text-ink">Use it for</span>
        <Segmented<Mode>
          label={`${b.title}: when to use`}
          value={mode}
          options={(["text_only", "always"] as const).map((m) => ({ value: m, label: b.modes[m] }))}
          onChange={(m) => save.mutate({ key: modeKey, value: m })}
        />
      </div>
    </div>
  );
}
