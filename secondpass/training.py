"""Prepare or run a local, completion-only LoRA job from a reviewed Second Pass export."""

import argparse
import hashlib
import json
import math
import os
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from .db import canonical, digest
from .evaluation import fingerprint
from .schema import Message, redact


def _model_manifest(model_dir):
    if not model_dir.is_dir() or not (model_dir / "config.json").is_file():
        raise ValueError("Provide a local model directory containing config.json")
    files = []
    for path in sorted(model_dir.iterdir()):
        if path.is_file() and path.suffix in {
            ".json",
            ".safetensors",
            ".model",
            ".spm",
            ".tiktoken",
            ".txt",
            ".jinja",
        }:
            files.append(path)
    for directory in ("chat_templates", "additional_chat_templates"):
        files.extend(sorted((model_dir / directory).glob("*.jinja")))
    hashes = {}
    for path in files:
        with path.open("rb") as stream:
            hashes[path.relative_to(model_dir).as_posix()] = hashlib.file_digest(
                stream, "sha256"
            ).hexdigest()
    return hashes


def prepare(dataset, model_dir, seed=17, *, max_steps=None, cpu=False):
    """Validate the export and fingerprint inputs without importing the training stack."""
    dataset, model_dir = Path(dataset), Path(model_dir)
    manifest = _model_manifest(model_dir)
    if max_steps is not None and (type(max_steps) is not int or max_steps < 1):
        raise ValueError("The optimizer step limit must be positive")
    rows, seen_prompts, licenses = [], set(), set()
    source = hashlib.sha256()
    with dataset.open("rb") as stream:
        for index, line in enumerate(stream, start=1):
            source.update(line)
            row = json.loads(line)
            if not isinstance(row, dict) or not all(
                isinstance(row.get(k), str) and row[k].strip()
                for k in ("source_trace", "data_license")
            ):
                raise ValueError(f"Line {index} lacks reviewed export provenance")
            if (
                not isinstance(row.get("messages"), list)
                or not 1 <= len(row["messages"]) <= 100
            ):
                raise ValueError(f"Line {index} lacks a supported conversation")
            messages = [Message.model_validate(m).model_dump() for m in row["messages"]]
            if (
                messages[-1]["role"] != "assistant"
                or not messages[-1]["content"].strip()
                or not any(
                    m["role"] == "user" and m["content"].strip() for m in messages
                )
            ):
                raise ValueError(
                    f"Line {index} requires a user request and a nonempty reviewed final answer"
                )
            messages = redact(messages)
            key = fingerprint(canonical(messages[:-1]))
            if key in seen_prompts:
                raise ValueError(f"Duplicate training input on line {index}")
            seen_prompts.add(key)
            licenses.add(redact(row["data_license"]))
            rows.append({"prompt": messages[:-1], "completion": messages[-1:]})
    if not rows:
        raise ValueError("Export contains no approved examples")
    return rows, {
        "method": "sft-lora",
        "base_model": str(model_dir.resolve()),
        "base_model_sha256": digest(canonical(manifest)),
        "base_files": manifest,
        "dataset_sha256": source.hexdigest(),
        "data_licenses": sorted(licenses),
        "examples": len(rows),
        "seed": seed,
        "rank": 8,
        "alpha": 16,
        "target_modules": "all-linear",
        "epochs": 1,
        "max_length": 512,
        "batch_size": 1,
        "learning_rate": 2e-4,
        "completion_only_loss": True,
        "max_steps": min(len(rows), max_steps) if max_steps is not None else len(rows),
        "device": "cpu" if cpu else "auto",
        "dtype": "float32",
    }


def train(rows, config, output):
    output = Path(output).absolute()
    if os.path.lexists(output):
        raise ValueError("Choose a new output directory")
    if not any(name.endswith(".safetensors") for name in config["base_files"]):
        raise ValueError("Training requires local safetensors base-model weights")
    os.environ.update(
        HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", HF_DATASETS_OFFLINE="1"
    )
    from datasets import Dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer, set_seed
    from trl import SFTConfig, SFTTrainer

    tokenizer = AutoTokenizer.from_pretrained(
        config["base_model"], local_files_only=True, trust_remote_code=False
    )
    if not tokenizer.chat_template:
        raise ValueError("The model tokenizer must define a chat template")
    for i, row in enumerate(rows, start=1):
        prompt_ids = tokenizer.apply_chat_template(
            row["prompt"], add_generation_prompt=True, return_dict=False
        )
        tokens = tokenizer.apply_chat_template(
            row["prompt"] + row["completion"], return_dict=False
        )
        if len(tokens) > config["max_length"]:
            raise ValueError(
                f"Example {i} exceeds the {config['max_length']}-token limit; review a shorter example"
            )
        if len(prompt_ids) >= len(tokens) or tokens[: len(prompt_ids)] != prompt_ids:
            raise ValueError(
                f"Chat template must preserve the prompt prefix and include the final target on example {i}"
            )

    set_seed(config["seed"])
    model = AutoModelForCausalLM.from_pretrained(
        config["base_model"],
        local_files_only=True,
        trust_remote_code=False,
        use_safetensors=True,
        dtype=config["dtype"],
    )
    output.parent.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(prefix=".secondpass-training-", dir=output.parent) as stage:
        trainer = SFTTrainer(
            model=model,
            processing_class=tokenizer,
            train_dataset=Dataset.from_list(rows),
            peft_config=LoraConfig(
                r=config["rank"],
                lora_alpha=config["alpha"],
                target_modules=config["target_modules"],
                task_type="CAUSAL_LM",
            ),
            args=SFTConfig(
                output_dir=stage,
                seed=config["seed"],
                data_seed=config["seed"],
                num_train_epochs=config["epochs"],
                max_steps=config["max_steps"],
                per_device_train_batch_size=config["batch_size"],
                gradient_accumulation_steps=1,
                max_length=config["max_length"],
                completion_only_loss=config["completion_only_loss"],
                learning_rate=config["learning_rate"],
                optim="adamw_torch",
                use_cpu=config["device"] == "cpu",
                bf16=False,
                fp16=False,
                push_to_hub=False,
                report_to="none",
                save_strategy="no",
                disable_tqdm=True,
            ),
        )
        result = trainer.train()
        if result.global_step != config["max_steps"] or not math.isfinite(
            result.training_loss
        ):
            raise ValueError(
                "Training did not finish the planned optimizer steps with a finite loss"
            )
        trainer.save_model(stage)
        provenance = {
            **config,
            "state": "completed",
            "optimizer_steps": result.global_step,
            "device_used": str(trainer.args.device),
            "training_loss": result.training_loss,
            "trainable_parameters": sum(
                p.numel() for p in trainer.model.parameters() if p.requires_grad
            ),
            "versions": {
                p: version(p)
                for p in (
                    "transformers",
                    "trl",
                    "torch",
                    "peft",
                    "datasets",
                    "accelerate",
                )
            },
        }
        (Path(stage) / "provenance.json").write_text(
            json.dumps(provenance, indent=2) + "\n"
        )
        if os.path.lexists(output):
            raise ValueError(
                "Output directory was created during training; choose a new directory"
            )
        Path(stage).rename(output)
    return provenance


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "dataset", type=Path, help="Approved Second Pass conversational JSONL export"
    )
    parser.add_argument(
        "model", type=Path, help="Trusted local causal model directory and tokenizer"
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run training after validating the configuration",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("adapter"),
        help="New directory for the trained adapter",
    )
    parser.add_argument(
        "--max-steps", type=int, help="Cap optimizer steps within one epoch"
    )
    parser.add_argument("--cpu", action="store_true", help="Force CPU training")
    parser.add_argument("--seed", type=int, default=17)
    args = parser.parse_args(argv)
    try:
        rows, config = prepare(
            args.dataset, args.model, args.seed, max_steps=args.max_steps, cpu=args.cpu
        )
        result = train(rows, config, args.output) if args.run else config
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Training setup: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
