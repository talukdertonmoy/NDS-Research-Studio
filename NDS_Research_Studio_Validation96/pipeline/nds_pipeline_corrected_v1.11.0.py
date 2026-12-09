#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Automated Narrative Divergence Score (NDS) pipeline — v1.11.0 coverage-aware composite branch
=====================================================================================

This development branch starts from the v1.8.0 implementation (itself derived from
v1.6.0) and adds model-assisted, evidence-constrained extraction for D3 and D4.

D3 hybrid extraction
--------------------
* Existing deterministic responsibility-claim rules remain the first extraction path.
* The existing NLI model screens additional candidate sentences against explicit
  responsibility/causal hypotheses; a candidate is accepted only if a dependency-based
  parser can recover structured actor/cause, action and/or consequence slots.
* Resultative follow-up sentences are linked to prior claims across a bounded body-text
  context window. A unique immediate same-paragraph link is deterministic; longer or
  competing links require NLI support and a clear winner. Ambiguous links remain unresolved.
* Candidate and linking evidence, model probabilities, thresholds, and exact character
  offsets are retained in the evidence audit. NLI is a proposal/ranking component, not
  an autonomous NDS scorer.

D4 hybrid source attribution
----------------------------
* FastCoref is an optional document-level coreference proposal model. Its character-span
  clusters are intersected with spaCy actor mentions and accepted only when exactly one
  type-compatible article actor remains.
* Conservative article-local aliases map explicit full-name/acronym pairs and unique
  organisation role descriptions (e.g. 'the central bank') without changing D2/D3 identity.
* If FastCoref is absent or fails, the deterministic evidence-ranked resolver remains
  available; unresolved/ambiguous speakers are never force-resolved.
* Coreference and alias decisions are written to the D4 audit trail.

v1.10.0 coverage repair
----------------------
* Require working dependencies and model loading before a scoring run.
* Retry failed/short article extraction with precision then recall extraction.
* Recover actor-directed status descriptions and source document compounds.
* Resolve referential D3 outcomes only from uniquely grounded body coreference.
* Keep strict composite validity; unresolved evidence never becomes a zero.
* Export per-dimension availability reasons and recovery diagnostics.

Preserved methodology
---------------------
* D1 and the D2 scoring formula are unchanged; D2 evidence extraction is extended.
* Existing D3/D4 0–4 scoring anchors and cross-article scoring logic are retained; the
  change is to candidate evidence extraction, not direct model-to-score substitution.
* Original D1-D4 score scales, extraction/scoring logic, model settings, event-alignment
  threshold, and D2 genuine-N/A exception are preserved.
* Composite v1.11 policy: calculate FULL NDS when all applicable dimensions are scored;
  calculate PARTIAL_3D or PARTIAL_2D when exactly three or two applicable dimensions
  have valid numeric scores; one available dimension is detection-only; zero is unavailable.
* Missing, non-comparable, technically failed, and evidence-insufficient dimensions are
  never converted to zero. Every partial score carries its dimension pattern, failure
  reasons, coverage, and theoretical full-composite lower/upper bounds.
* Full and partial results are separate fields. Cross-pair comparisons are grouped by
  identical dimension coverage patterns; partial percentages are not silently treated
  as full four-dimensional NDS values.

Development and validation status
---------------------------------
This is an experimental development branch. Hybrid candidate/link thresholds are
provisional and require validation against human-labelled evidence. The FastCoref
component is optional and must be verified in the user's runtime. Passing unit tests
and successful model loading do not establish extraction precision/recall or NDS
validity. A full 200-pair model-backed run and held-out human evaluation are required
before considering a release.

Commands
--------
  python nds_pipeline_corrected_v1.11.0.py self-test
  python nds_pipeline_corrected_v1.11.0.py init-config --out nds_config.json
  python nds_pipeline_corrected_v1.11.0.py scoring-fingerprint --config nds_pinned_config.json
  python nds_pipeline_corrected_v1.11.0.py pin-models --threshold-json result.json --out nds_pinned_config.json
  python nds_pipeline_corrected_v1.11.0.py score --dataset pairs_extracted_chrome.xlsx --threshold-json result.json --allow-provisional --out nds_v1_11_run

NDS measures narrative-presentation difference. It is NOT a score of truth,
misinformation, political bias, accuracy, journalistic quality or credibility.
"""

from __future__ import annotations

import argparse
import collections
import copy
import datetime as _dt
import hashlib
import json
import logging
import math
import platform
import re
import sys
import traceback
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

LOG = logging.getLogger("nds")

PIPELINE_VERSION = "NDS-AUTO-1.11.0"
SCORING_RULES_VERSION = "NDS-FINAL-AUTOMATED-PLAN-0to4-v1.11.0"

# --------------------------------------------------------------------------------------
# Status codes (Section 9.2)
# --------------------------------------------------------------------------------------
ARTICLE_EXTRACTION_FAILED = "ARTICLE_EXTRACTION_FAILED"
ALIGNMENT_UNAVAILABLE = "ALIGNMENT_UNAVAILABLE"
REJECTED_ALIGNMENT_BELOW_THRESHOLD = "REJECTED_ALIGNMENT_BELOW_THRESHOLD"
EVENT_ALIGNMENT_PASS = "EVENT_ALIGNMENT_PASS"
SHARED_NLP_FAILED = "SHARED_NLP_FAILED"
D1_SCORING_FAILED = "D1_SCORING_FAILED"
D2_NA_VALID = "D2_NA_VALID"
D2_SCORING_FAILED = "D2_SCORING_FAILED"
NO_COMPARABLE_PORTRAYAL = "NO_COMPARABLE_PORTRAYAL"
D3_SCORING_FAILED = "D3_SCORING_FAILED"
D4_SCORING_FAILED = "D4_SCORING_FAILED"
DIMENSION_SCORING_FAILED = "DIMENSION_SCORING_FAILED"
QC_VALIDATION_FAILED = "QC_VALIDATION_FAILED"
SCORING_COMPLETE = "SCORING_COMPLETE"
SCORING_COMPLETE_PARTIAL = "SCORING_COMPLETE_PARTIAL"
NDS_DETECTION_ONLY = "NDS_DETECTION_ONLY"
NDS_UNAVAILABLE_INSUFFICIENT_DIMENSIONS = "NDS_UNAVAILABLE_INSUFFICIENT_DIMENSIONS"

STATUS_OK = "OK"
STATUS_NA = "N/A"
# A dimension that was measured successfully but whose two articles have no common basis for a score
# (for D3: each article's primary responsibility account concerns a different outcome). It is neither a
# score nor a scoring failure, and it never becomes a numeric D3 or an NDS contradiction.
STATUS_NON_COMPARABLE = "NON_COMPARABLE"
D3_NON_COMPARABLE_OUTCOMES = "D3_NON_COMPARABLE_OUTCOMES"
NDS_UNAVAILABLE_NON_COMPARABLE = "NDS_UNAVAILABLE_D3_NON_COMPARABLE"

# --------------------------------------------------------------------------------------
# Default, versioned configuration (Section 12)
# --------------------------------------------------------------------------------------
DEFAULT_CONFIG: Dict[str, Any] = {
    "config_version": "nds-config-1.11.0",
    "task_thresholds_status": "PROVISIONAL_UNVALIDATED",
    "task_thresholds_version": None,
    "task_thresholds_note": None,
    "task_thresholds_validation": None,
    "model_revisions_pinned": False,
    "model_pin_timestamp_utc": None,
    "runtime": {"device": "auto", "seed": 13, "batch_size": 16},
    "ingestion": {
        "min_body_words": 40,
        "fetch_timeout_note": "trafilatura default; two download attempts, precision then recall extraction",
        "boilerplate_patterns": [
            r"^(read more|also read|related|see also|recommended)\b.*$",
            r"^(advertisement|sponsored|subscribe|sign up|follow us|share this|click here)\b.*$",
            r"^(copyright|©|all rights reserved).*$",
            r"^(photo|file photo|image|picture)\s*:.*$",
        ],
        "straighten_quotes": True,
    },
    "event_alignment": {
        "model": "sentence-transformers/all-mpnet-base-v2",
        "model_revision": None,
        "representation": "first 200 body words",
        "n_words": 200,
        "include_headline": False,
        "normalize_embeddings": True,
        "similarity": "raw cosine (dot product of unit-normalised embeddings, clipped to [-1, 1])",
        "input_text": "raw_body_as_in_find_threshold",
        "decision_rule": "similarity_score >= threshold",
        "threshold": None,
        "threshold_source": None,
        "calibration_max_sequence_tokens": None,
        "calibration_model_revision": None,
        "calibration_json_sha256": None,
        "selection_objective": "positive-class F1; tie-break higher precision, then higher threshold",
    },
    "shared_nlp": {
        "spacy_model": "en_core_web_sm",
        "lead_min_words": 12,
        "opening_paragraphs": 3,
        "min_direct_quote_words": 4,
        "coref_window_sentences": 3,
        "quote_speaker_max_char_distance": 180,
        "alias_method": "title-strip + surname-unique + acronym/initials-unique + exact key",
        "coreference_method": "FastCoref document-level clusters + article-local aliases + deterministic type/speaker validation; conservative fallback if unavailable",
        "fastcoref_enabled": True,
        "fastcoref_model": "biu-nlp/f-coref",
        "fastcoref_max_tokens_in_batch": 4096,
        "quote_speaker_sentence_window": 2,
        "pronoun_resolution_margin": 1.5,
        "include_gpe_actors_when_agentive": True,
        "lexical_resource": "wordnet",
        "wordnet_senses_considered": 3,
        "actor_rule": (
            "common noun is an actor if, among its first k WordNet senses, the first sense or at "
            "least half of the senses are a person / social group / organisation"
        ),
        "unknown_noun_speaker_policy": "keep",
        # v1.9.0 hybrid D4 attribution policy (all values are part of the scoring fingerprint).
        "attribution_cue_policy": "evidence_first",
        "pronoun_resolution_policy": "best_supported_type_compatible_antecedent_with_minimum_evidence_margin",
        "untagged_quote_paragraph_continuation": True,
        "quoted_phrase_requires_clause_or_adjacent_cue": True,
    },
    "similarity_model": {
        "model": "sentence-transformers/all-mpnet-base-v2",
        "model_revision": None,
        "normalize_embeddings": True,
    },
    "D1": {
        "issue_representation": "subject + governing verb + object/complement lemmas",
        "embedding_input": "representation",  # Plan Step 2 & Step 5: embed concise issue representation
        "within_article_merge_threshold": 0.62,
        "issue_match_threshold": 0.55,
        # Plan Section 5.2 step 5: passing the similarity threshold is not sufficient on
        # its own; the two issue clusters must also share event context.
        "require_contextual_issue_match": True,
        "context_min_shared_lemmas": 2,
        "context_min_lemma_overlap": 0.50,
        "min_clause_content_tokens": 3,
        "substantive_min_sentences": 2,
        "substantive_min_paragraphs": 2,
        "developed_clause_min_words": 25,
        "meaningful_overlap_min_matches": 1,
        "multiple_passing_min_count_for_score_2": 2,
    },
    "D2": {
        "model": "yangheng/deberta-v3-base-absa-v1.1",
        "model_revision": None,
        "input_format": "tokenizer(text=span, text_pair=actor_surface_form)",
        "label_map": None,
        "max_length": 256,
        "max_span_tokens": 60,
        "window_tokens": 25,
        "narrator_authored_primary": True,
        "exclude_speaker_only_mentions": True,
        "mask_quoted_text_in_narrator_spans": True,
        "quote_mask_placeholder": "[quote omitted]",
        "min_scored_span_words": 3,
        # Plan Section 6.2 Step 3: a span is portrayal evidence only when it actually
        # characterizes, evaluates or describes the actor. A bare mention, a locative or
        # list reference, or the subject of a reporting verb is not a characterization.
        "require_characterizing_evidence": True,
        "min_characterizing_signals": 1,
        "allow_role_descriptor_as_portrayal": True,
        # Plan Section 6.2 Step 2: cross-article identity requires entity evidence AND
        # role/event context. Name equality, surname/acronym variants and similar roles
        # alone never establish identity; shared event context is mandatory.
        "require_identity_role_event_support": True,
        "identity_min_shared_event_terms": 2,
        "identity_min_event_overlap": 0.10,
        "identity_min_shared_role_terms": 1,
        "near_duplicate_jaccard": 0.90,
        "within_actor_aggregation": "median",
        "across_actor_aggregation": "mean",
        "scale_multiplier": 2.0,
        # Plan Section 6.5, row 1: when at least one shared actor has valid narrator-authored
        # estimates in both articles, D2 is computed from those comparable actors. Only row 4
        # (no comparable actor at all) fails D2; neutral is never inferred for a missing actor.
        "partial_actor_policy": "score_comparable_actors",
        "decimals": 4,
    },
    "D3": {
        "model": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli",
        "outcome_context_window_sentences": 4,
        "hybrid_extraction_enabled": True,
        "hybrid_candidate_entailment_min": 0.68,
        "hybrid_candidate_neutral_margin": 0.08,
        "hybrid_context_entailment_min": 0.65,
        "hybrid_context_margin": 0.10,
        "hybrid_implicit_outcome_entailment_min": 0.72,
        "hybrid_implicit_outcome_neutral_margin": 0.12,
        "hybrid_implicit_outcome_signal_required": True,
        "hybrid_candidate_hypotheses": [
            "The sentence attributes an event or consequence to an actor's action, decision, failure, or omission.",
            "The sentence assigns responsibility or blame for an outcome to a person, group, institution, or contributing factor.",
            "The sentence states that a cause, action, or omission produced, worsened, prevented, or contributed to an outcome."
        ],
        "model_revision": None,
        "premise_hypothesis_format": "claim evidence span (A) -> claim evidence span (B), both directions",
        "label_map": None,
        "max_length": 384,
        "entailment_min": 0.60,
        "contradiction_min": 0.60,
        "outcome_match_threshold": 0.50,
        "outcome_match_high_semantic_threshold": 0.72,
        "outcome_match_min_token_overlap": 0.20,
        "distinct_outcome_max_similarity": 0.35,
        "cause_match_threshold": 0.60,
        "within_article_outcome_match_threshold": 0.50,
        "score4_min_claim_strength": 3,
        "compare_both_directions": True,
        "require_same_outcome": True,
        "require_contextual_incompatibility_for_score_4": True,
    },
    "D4": {
        "role_description_procedure": "descriptor (appositive/compound/entity type) + attributed content excerpt",
        "role_content_words": 30,
        "role_match_threshold": 0.50,
        "descriptor_weight": 0.70,
        "description_weight": 0.30,
        "role_context_min_similarity": 0.35,
        "role_context_strong_similarity": 0.60,
        "role_context_min_shared_terms": 2,
        # Plan Section 8.2 step 6 requires the role-match threshold plus contextual
        # checks, but does not prescribe this project-specific functional-category
        # taxonomy. The categories are therefore reported for audit only by default;
        # "veto" changes valid functional-role matches and requires prior validation.
        "role_category_mode": "audit_only",
        "use_role_category_compatibility_check": False,
        "matching": "maximum total eligible similarity, one-to-one, unmatched allowed",
        "dominant_share_min": 0.40,
        "supporting_min_words": 25,
        "supporting_min_attributions": 2,
    },
    "composite": {
        "weights": "equal",
        "denominator_all_four": 16,
        "denominator_d2_na": 12,
        "nds_decimals": 2,
        "partial_enabled": True,
        "minimum_dimensions_for_partial": 2,
        "one_dimension_policy": "DETECTION_ONLY",
        "zero_dimensions_policy": "UNAVAILABLE",
        "partial_formula": "sum(valid_available_dimension_scores) / (4 * available_scored_dimensions) * 100",
        "bounds_formula": "sum_available / (4 * applicable_dimensions) through (sum_available + 4 * missing_applicable_dimensions) / (4 * applicable_dimensions), scaled to 100",
        "comparison_policy": "compare partial values directly only within identical available-dimension patterns; use full-NDS bounds for cross-pattern ordering",
        "null_policy": "never impute missing dimensions; preserve evidence, non-comparable, and technical-failure reasons",
    },
}

# --------------------------------------------------------------------------------------
# Lexicons
# --------------------------------------------------------------------------------------
REPORTING_VERBS = {
    "say", "tell", "state", "claim", "allege", "add", "note", "explain", "report", "announce",
    "confirm", "deny", "insist", "argue", "warn", "acknowledge", "admit", "assert", "suggest",
    "describe", "recall", "write", "estimate", "predict", "disclose", "reveal", "declare",
    "mention", "maintain", "contend", "observe", "remark", "stress", "emphasise", "emphasize",
    "urge", "demand", "accuse", "blame", "comment", "inform", "show", "indicate", "find",
    "conclude", "point", "reiterate", "complain", "testify", "quote",
}
SHOW_VERBS = {"show", "indicate", "find", "conclude", "reveal", "suggest", "read"}
# D4 speech/attribution verbs (v1.6.0). REPORTING_VERBS is left unchanged because D1/D2 use it.
# Additions are speech-act verbs from VerbNet 3 classes say-37.7*, tell-37.2, inquire-37.1.2,
# advise-37.9, promise-37.13, complain-37.8, confess-37.10 and transfer_mesg-37.1.1-1 (read, quote).
# A listed verb is only an attribution cue after content evidence is found (see _attributions).
ATTRIBUTION_VERBS = REPORTING_VERBS | {
    "ask", "reply", "respond", "retort", "exclaim", "lament", "share", "post", "tweet", "vow",
    "pledge", "promise", "assure", "caution", "propose", "recommend", "repeat", "relate", "recount",
    "speak", "talk", "shout", "proclaim", "voice", "utter", "read", "question", "advise",
    "notify", "object", "boast", "hint", "volunteer", "interject", "convey", "discuss", "continue",
}
# Verbs that count as attribution only with a clausal complement ("he continued, the problems ...");
# "prices continued to rise" is an ordinary narrative use and must not become a cue.
CLAUSAL_ONLY_VERBS = {"continue"}
CORE_SPEECH_VERBS = {"say", "state", "announce", "claim", "add", "note", "tell", "argue", "declare", "explain",
                     "warn", "mention", "assert", "maintain", "stress", "emphasize", "insist", "observe", "remark"}
# Stance verbs whose noun-phrase object ("denied the allegation") counts as attributed content.
# "announce" is deliberately absent: "announcing the first-ever monetary policy" is an action.
STANCE_OBJECT_VERBS = {"deny", "confirm", "admit", "acknowledge"}
RELATIVE_PRONOUNS = {"who", "whom", "which", "that"}
PRONOUN_CLASS = {
    "he": "person", "him": "person", "himself": "person", "she": "person", "her": "person", "herself": "person",
    "it": "thing", "its": "thing", "itself": "thing",
    "they": "plural", "them": "plural", "their": "plural", "theirs": "plural", "themselves": "plural",
}
SUBJECT_DEPS = {"nsubj", "nsubjpass", "agent"}

# D2 characterization cues (Plan Section 6.2 Step 3). A candidate span qualifies as
# portrayal evidence only when one of these applies to the actor itself: a
# role/appositive descriptor, an evaluative modifier, a copular/complement description, or
# the actor as the patient of an evaluative verb. Merely containing the name is not enough.
EVALUATIVE_VERBS = {
    "accuse", "allege", "blame", "praise", "criticize", "criticise", "condemn", "denounce",
    "defend", "hail", "slam", "commend", "honor", "honour", "thank", "congratulate",
    "mock", "ridicule", "attack", "target", "question", "challenge", "describe", "depict",
    "portray", "label", "brand", "dub", "elect", "appoint", "designate", "exonerate",
    "absolve", "vindicate", "suspect", "investigate", "arrest", "detain", "charge", "indict",
    "sue", "warn", "threaten", "praise", "celebrate", "mourn", "salute", "rebuke", "scold",
    "fault", "credit", "commend", "applaud", "disparage", "vilify", "defame", "clear",
}
# Patient-directed verbs whose passive/object use describes the actor's situation (fate,
# legal status, treatment). "Workers were killed" and "X was suspended" characterize X.
VICTIM_VERBS = {
    "kill", "injure", "wound", "hurt", "trap", "strand", "displace", "evacuate", "rescue",
    "save", "free", "release", "abduct", "kidnap", "assault", "beat", "harass", "abuse",
    "torture", "fine", "ban", "suspend", "dismiss", "sack", "fire", "lay off", "evict",
    "hospitalise", "hospitalize", "quarantine", "deport", "expel", "oust", "overthrow",
}
EVALUATIVE_VERBS |= VICTIM_VERBS
# Intransitive status/fate verbs that describe the actor when the actor is their subject.
INTRANSITIVE_STATUS_VERBS = {
    "die", "perish", "survive", "escape", "flee", "resign", "retire", "quit", "collapse",
    "faint", "protest", "march", "suffer", "recover", "starve", "drown", "burn",
    "struggle", "grapple", "thrive", "prosper", "deteriorate", "flourish", "stumble",
}
ACTOR_SITUATION_NOUNS = {
    "difficulty", "hardship", "crisis", "pressure", "challenge", "threat", "risk",
    "loss", "shortage", "obstacle", "setback", "success", "achievement", "scrutiny",
    "criticism", "discrimination", "persecution", "harassment", "injury", "failure",
}
EVALUATIVE_ADJECTIVES = {
    "corrupt", "brave", "heroic", "cowardly", "veteran", "experienced", "senior", "former",
    "disgraced", "jailed", "detained", "accused", "alleged", "controversial", "popular",
    "respected", "powerful", "wealthy", "ruthless", "incompetent", "negligent", "reckless",
    "honest", "dedicated", "committed", "loyal", "defiant", "embattled", "ousted", "fired",
    "sacked", "injured", "wounded", "killed", "dead", "missing", "guilty", "innocent",
    "liable", "responsible", "reliable", "credible", "beloved", "feared", "notorious",
    "prolific", "young", "elderly", "aging", "local", "prominent", "leading", "top",
    "criticized", "praised", "blamed", "suspected", "wanted", "convicted", "acquitted",
}
TRAIT_NOUNS = {
    "hero", "villain", "victim", "culprit", "mastermind", "veteran", "rookie", "ally",
    "rival", "critic", "supporter", "opponent", "advocate", "champion", "whistleblower",
    "fugitive", "suspect", "defendant", "survivor", "witness", "leader", "founder", "pioneer",
    "figure", "activist", "insider", "outsider", "beneficiary", "perpetrator", "mastermind",
}
DESCRIPTIVE_COPULAS = {"be", "seem", "appear", "become", "remain", "look", "sound", "feel"}
ROLE_NOUNS = {
    "dr", "prof", "professor", "justice", "judge", "president", "minister", "prime", "chief",
    "secretary", "general", "inspector", "officer", "superintendent", "commissioner", "mayor",
    "governor", "senator", "representative", "mp", "md", "ceo", "chairman", "chairperson",
    "director", "adviser", "advisor", "barrister", "advocate", "engineer", "spokesperson",
    "spokesman", "spokeswoman", "delegate", "employee", "worker", "resident", "analyst",
    "researcher", "scientist", "economist", "consultant", "volunteer", "member", "head",
    "chair", "treasurer", "founder", "owner", "manager", "supervisor", "operator",
    "technician", "nurse", "teacher", "student", "parent", "relative", "neighbour",
    "neighbor", "citizen", "official", "leader", "candidate", "lawmaker", "legislator",
    "diplomat", "envoy", "ambassador", "soldier", "prosecutor", "lawyer", "counsel",
    "attorney", "magistrate", "victim", "witness", "survivor", "activist", "expert",
}
IDENTITY_STOPWORDS = {
    "the", "and", "for", "from", "with", "that", "this", "his", "her", "their", "its",
    "who", "which", "whom", "was", "were", "are", "has", "have", "had", "been", "being",
    "said", "says", "told", "also", "after", "before", "into", "over", "under", "about",
    "they", "them", "she", "him", "you", "our", "but", "not", "all", "any", "can", "will",
}
PRONOUNS_SINGULAR = {"he", "she", "him", "her"}
PRONOUNS_PLURAL = {"they", "them"}
TITLE_TOKENS = {
    "mr", "mrs", "ms", "miss", "dr", "prof", "professor", "sir", "dame", "lord", "justice", "judge",
    "president", "minister", "prime", "chief", "secretary", "general", "gen", "col", "lt", "maj",
    "capt", "sgt", "inspector", "officer", "superintendent", "commissioner", "mayor", "governor",
    "senator", "rep", "mp", "md", "ceo", "chairman", "chairperson", "director", "adviser", "advisor",
    "sheikh", "begum", "barrister", "advocate", "engineer", "the",
}
FUNCTION_CATEGORIES: Dict[str, set] = {
    "government_official": {
        "minister", "ministry", "government", "official", "secretary", "commissioner", "mayor",
        "adviser", "advisor", "department", "authority", "administration", "regulator",
        "commission", "council", "cabinet", "president", "governor", "deputy", "upazila",
        "district", "municipal", "corporation", "directorate", "bureau", "agency", "office",
    },
    "law_enforcement_emergency": {
        "police", "officer", "inspector", "superintendent", "rab", "army", "military", "soldier",
        "firefighter", "fire", "rescue", "rescuer", "guard", "constable", "detective", "cid",
        "investigator", "dmp", "battalion", "emergency", "paramedic", "navy", "coast",
    },
    "legal_judicial": {
        "court", "judge", "prosecutor", "lawyer", "counsel", "attorney", "advocate",
        "magistrate", "tribunal", "barrister", "bench", "justice",
    },
    "business": {
        "company", "ceo", "owner", "manager", "chairman", "firm", "factory", "trader",
        "businessman", "businessmen", "merchant", "chamber", "industry", "executive", "bank",
        "management", "shareholder", "investor", "exporter", "importer", "retailer", "employer",
        "bgmea", "fbcci", "shopkeeper", "dealer", "director", "md",
    },
    "workers_unions": {
        "worker", "labourer", "laborer", "employee", "union", "staff", "driver", "crew", "operator",
        "garment", "porter",
    },
    "affected_citizens": {
        "resident", "victim", "witness", "eyewitness", "survivor", "villager", "passenger",
        "relative", "family", "mother", "father", "son", "daughter", "brother", "sister", "wife",
        "husband", "local", "citizen", "shopper", "farmer", "student", "patient", "commuter",
        "consumer", "neighbour", "neighbor", "parent", "householder", "tenant", "pedestrian",
    },
    "experts": {
        "expert", "analyst", "economist", "professor", "researcher", "academic", "scientist",
        "engineer", "specialist", "consultant", "scholar", "university", "institute",
        "think", "planner", "doctor", "physician",
    },
    "ngo_civil_society": {
        "ngo", "activist", "rights", "campaigner", "advocacy", "foundation", "charity",
        "civil", "society", "trust", "volunteer", "tib", "ask",
    },
    "opposition_political": {
        "opposition", "party", "politician", "lawmaker", "bnp", "jamaat", "league", "mp",
        "candidate", "leader",
    },
    "international": {
        "un", "nations", "unicef", "unhcr", "imf", "embassy", "ambassador", "diplomat",
        "international", "foreign", "unesco", "unfpa", "undp", "fao",
    },
}
D4_POSTVERBAL_SPEAKER_NOUNS = set(ROLE_NOUNS) | set().union(*FUNCTION_CATEGORIES.values()) | {
    "government", "ministry", "authority", "authorities", "official", "officials", "spokesperson",
    "spokesman", "spokeswoman", "sources", "witnesses", "committee", "commission", "board",
    "parliament", "cabinet", "administration", "department", "agency", "central bank",
}

CAUSAL_DIRECT_VERBS = {
    "cause", "trigger", "spark", "provoke", "fuel", "prompt", "ignite", "worsen",
    "exacerbate", "create", "produce", "induce", "precipitate", "aggravate",
}
# Verbs whose direct-object plus result complement can express a concrete consequence.
# These are handled by a separate D3 pattern so ordinary uses do not become causal claims.
D3_RESULTATIVE_VERBS = {
    "leave", "force", "kill", "injure", "wound", "displace", "destroy", "evict",
    "shut", "close", "halt", "disrupt", "strand", "trap", "deport",
}
# Candidate consequence sentences without explicit discourse connectives. These are only
# candidates: an NLI relation gate must still connect them to a prior responsibility claim.
D3_IMPLICIT_OUTCOME_SIGNAL_RE = re.compile(
    r"\b(?:was|were|has been|had been|became|remained|faced|suffered|lost|left|forced|"
    r"closed|halted|fell|rose|increased|decreased|declined|collapsed|displaced|damaged|"
    r"destroyed|injured|killed|evacuated|stranded|trapped|suspended|dismissed|cancelled|"
    r"canceled|rejected|blocked|disrupted|flooded|died|drowned|burned|burnt|resigned|"
    r"evicted|homeless|shortage|damage|loss|injuries|deaths|closure|disruption|unrest|"
    r"displacement|flooding|casualties|bankruptcy|layoffs|job losses)\b", re.I
)
CAUSAL_PREP_VERBS = {"lead": "to", "contribute": "to", "result": "in"}
FROM_VERBS = {"stem", "result", "arise"}
PREVENTION_VERBS = {"prevent", "avert", "stop", "avoid", "mitigate"}
OMISSION_VERBS = {"fail", "neglect", "ignore", "overlook"}
RESPONSIBILITY_ADJ = {"responsible", "liable", "accountable", "culpable", "guilty", "negligent"}
EXONERATION_VERBS = {"exonerate", "absolve", "clear", "acquit", "vindicate"}
DENIAL_VERBS = {"deny", "reject", "dismiss", "refute", "rebut", "disown"}
UNCERTAINTY_MARKERS = {
    "may", "might", "could", "possibly", "perhaps", "likely", "unlikely", "probably", "suspected",
    "suspect", "believed", "unclear", "unconfirmed", "apparently", "reportedly", "speculation",
    "presumably", "suspicion",
}
ALLEGATION_MARKERS = {
    "alleged", "allegedly", "allegation", "allege", "claim", "claimed", "accuse", "accused", "accusation",
}
EXCLUSIVITY_MARKERS = re.compile(
    r"\b(solely|only|entirely|sole|alone|purely|nothing to do with|not .{1,40}? but|rather than|ruled out|rule out|instead)\b",
    re.I,
)
CO_CAUSE_MARKERS = re.compile(
    r"\b(?:also contributed|contributing factors?|one (?:of (?:the |several |many )?)?contributing factors?"
    r"|one of (?:the |several |many )?causes|among (?:the |other )?(?:causes|factors)"
    r"|partly (?:caused|due to|because)|in part (?:due to|because)|partially caused)\b", re.I,
)
PREP_CAUSE_PATTERNS = re.compile(
    r"\b(due to|because of|owing to|as a result of|thanks to|in the wake of|caused by|blamed on|attributed to)\s+([^,.;:!?]+)",
    re.I,
)
BECAUSE_PATTERN = re.compile(r"\bbecause\s+(?!of\b)([^.;:!?]+)", re.I)

# --------------------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------------------

def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def first_n_words(text: str, n: int) -> str:
    return " ".join(str(text or "").split()[:n])


def word_count(text: str) -> int:
    return len(str(text or "").split())


def norm_key(text: str) -> str:
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    t = re.sub(r"'s\b", "", t)
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def token_jaccard(a: str, b: str) -> float:
    sa, sb = set(norm_key(a).split()), set(norm_key(b).split())
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def json_default(o: Any) -> Any:
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, set):
        return sorted(o)
    if isinstance(o, Path):
        return str(o)
    return str(o)


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False, default=json_default)


def config_hash(cfg: Dict[str, Any]) -> str:
    return sha256_text(canonical_json(cfg))[:16]


# Operational thresholds that must be validated on a labelled set and frozen, with a
# version, before production scoring (Plan Section 12.1). Event alignment is calibrated
# separately and is not part of this block.
TASK_THRESHOLD_PATHS: Tuple[str, ...] = (
    "D1.within_article_merge_threshold",
    "D1.issue_match_threshold",
    "D1.context_min_shared_lemmas",
    "D1.context_min_lemma_overlap",
    "D1.developed_clause_min_words",
    "D2.min_scored_span_words",
    "D2.identity_min_shared_event_terms",
    "D2.identity_min_event_overlap",
    "D2.identity_min_shared_role_terms",
    "D2.near_duplicate_jaccard",
    "D3.entailment_min",
    "D3.contradiction_min",
    "D3.outcome_match_threshold",
    "D3.outcome_match_high_semantic_threshold",
    "D3.outcome_match_min_token_overlap",
    "D3.distinct_outcome_max_similarity",
    "D3.cause_match_threshold",
    "D3.within_article_outcome_match_threshold",
    "D3.hybrid_candidate_entailment_min",
    "D3.hybrid_candidate_neutral_margin",
    "D3.hybrid_context_entailment_min",
    "D3.hybrid_context_margin",
    "D3.hybrid_implicit_outcome_entailment_min",
    "D3.hybrid_implicit_outcome_neutral_margin",
    "D4.role_match_threshold",
    "D4.descriptor_weight",
    "D4.description_weight",
    "D4.role_context_min_similarity",
    "D4.role_context_strong_similarity",
    "D4.role_context_min_shared_terms",
    "D4.dominant_share_min",
    "D4.supporting_min_words",
    "D4.supporting_min_attributions",
)


def task_threshold_block(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The exact D1/D2/D3/D4 operational parameters a frozen configuration pins."""
    out: Dict[str, Any] = {}
    for path in TASK_THRESHOLD_PATHS:
        sec, key = path.split(".", 1)
        if isinstance(cfg.get(sec), dict) and key in cfg[sec]:
            out[path] = cfg[sec][key]
    return out


def task_thresholds_sha256(cfg: Dict[str, Any]) -> str:
    return sha256_text(canonical_json(task_threshold_block(cfg)))


def pipeline_source_sha256() -> str:
    """SHA-256 of the exact running Python source file for release provenance."""
    try:
        source_path = Path(__file__).resolve()
        return hashlib.sha256(source_path.read_bytes()).hexdigest()
    except Exception as exc:
        raise RuntimeError(f"Could not hash pipeline source file: {exc}") from exc


def scoring_config_sha256(cfg: Dict[str, Any]) -> str:
    """Hash all non-alignment settings that can affect scoring, not release metadata."""
    sections = ("runtime", "ingestion", "shared_nlp", "similarity_model", "D1", "D2", "D3", "D4", "composite")
    payload = {name: cfg[name] for name in sections}
    payload.update(pipeline_version=PIPELINE_VERSION, scoring_rules_version=SCORING_RULES_VERSION)
    return sha256_text(canonical_json(payload))


def provisional_threshold_report(cfg: Dict[str, Any]) -> Dict[str, Any]:
    status = str(cfg.get("task_thresholds_status", "PROVISIONAL_UNVALIDATED")).upper()
    return {
        "status": status,
        "config_version": cfg.get("config_version"),
        "task_thresholds_version": cfg.get("task_thresholds_version"),
        "thresholds_sha256": task_thresholds_sha256(cfg),
        "scoring_config_sha256": scoring_config_sha256(cfg),
        "operational_thresholds": task_threshold_block(cfg),
        "provisional_keys": sorted(TASK_THRESHOLD_PATHS) if status != "FROZEN" else [],
        "validation_required": status != "FROZEN",
    }


def safe_id(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text))[:120] or "PAIR"


class ModuleFailure(Exception):
    """Raised inside a scoring module when a technical failure must yield a failure status."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------------------
# Stage 1 - Ingestion
# --------------------------------------------------------------------------------------

@dataclass
class Article:
    side: str
    article_id: str
    url: str = ""
    headline: str = ""
    publisher: str = ""
    publication_date: str = ""
    body: str = ""
    raw_body: str = ""
    paragraphs: List[Dict[str, Any]] = field(default_factory=list)
    extraction_status: str = "OK"
    extraction_error: str = ""
    source_mode: str = "text"
    normalisation: Dict[str, Any] = field(default_factory=dict)
    sha256: str = ""

    @property
    def failed(self) -> bool:
        return self.extraction_status != "OK"

    def to_record(self) -> Dict[str, Any]:
        return {
            "side": self.side, "article_id": self.article_id, "url": self.url,
            "headline": self.headline, "publisher": self.publisher,
            "publication_date": self.publication_date, "body": self.body,
            "paragraphs": self.paragraphs, "extraction_status": self.extraction_status,
            "extraction_error": self.extraction_error, "source_mode": self.source_mode,
            "normalisation": self.normalisation, "sha256": self.sha256,
            "raw_body_sha256": sha256_text(self.raw_body),
            "word_count": word_count(self.body),
        }


def normalise_text(text: str, cfg: Dict[str, Any]) -> str:
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = t.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").replace("\u200b", "")
    if cfg["ingestion"].get("straighten_quotes", True):
        t = (t.replace("\u201c", '"').replace("\u201d", '"').replace("\u201e", '"')
               .replace("\u00ab", '"').replace("\u00bb", '"')
               .replace("\u2018", "'").replace("\u2019", "'").replace("\u201a", "'"))
    t = t.replace("\u2013", "-").replace("\u2014", " - ")
    return t


def split_paragraphs(body: str, cfg: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    pats = [re.compile(p, re.I) for p in cfg["ingestion"]["boilerplate_patterns"]]
    raw = re.split(r"\n+", body)
    seen = set()
    paras: List[str] = []
    removed_boiler, removed_dupe = 0, 0
    for p in raw:
        p = re.sub(r"[ \t]+", " ", p).strip()
        if not p:
            continue
        if any(rx.match(p) for rx in pats):
            removed_boiler += 1
            continue
        k = norm_key(p)
        if k in seen and len(k) > 0:
            removed_dupe += 1
            continue
        seen.add(k)
        paras.append(p)
    return paras, {"boilerplate_paragraphs_removed": removed_boiler, "duplicate_paragraphs_removed": removed_dupe}


def freeze_article(side: str, article_id: str, headline: str, body: str, cfg: Dict[str, Any], *,
                   url: str = "", publisher: str = "", publication_date: str = "",
                   source_mode: str = "text", extraction_status: str = "OK",
                   extraction_error: str = "") -> Article:
    art = Article(side=side, article_id=article_id, url=str(url or ""), publisher=str(publisher or ""),
                  publication_date=str(publication_date or ""), source_mode=source_mode)
    art.raw_body = str(body or "").strip()
    try:
        headline_n = re.sub(r"\s+", " ", normalise_text(headline, cfg)).strip()
        body_n = normalise_text(body, cfg)
        paras, info = split_paragraphs(body_n, cfg)
        joined = "\n\n".join(paras)
        offs, pos = [], 0
        for i, p in enumerate(paras):
            offs.append({"paragraph_id": f"P{i + 1}", "index": i, "char_start": pos, "char_end": pos + len(p), "text": p})
            pos += len(p) + 2
        art.headline, art.body, art.paragraphs = headline_n, joined, offs
        art.normalisation = {"unicode": "NFKC", "quotes_straightened": cfg["ingestion"].get("straighten_quotes", True), **info}
        art.extraction_status, art.extraction_error = extraction_status, extraction_error
        if art.extraction_status == "OK":
            if word_count(joined) < int(cfg["ingestion"]["min_body_words"]):
                art.extraction_status = "FAILED"
                art.extraction_error = f"body shorter than min_body_words ({word_count(joined)} words)"
        art.sha256 = sha256_text(canonical_json({"headline": art.headline, "body": art.body}))
    except Exception as exc:
        art.extraction_status, art.extraction_error = "FAILED", f"normalisation error: {exc}"
    return art


def fetch_article(url: str, side: str, article_id: str, cfg: Dict[str, Any]) -> Article:
    try:
        import trafilatura  # type: ignore
    except ImportError:
        return freeze_article(side, article_id, "", "", cfg, url=url, source_mode="url",
                              extraction_status="FAILED", extraction_error="trafilatura not installed")
    try:
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            raise RuntimeError("download returned no content")
        errors = []
        for mode in ("precision", "recall"):
            try:
                doc = trafilatura.bare_extraction(downloaded, url=url, with_metadata=True,
                    include_comments=False, include_tables=False,
                    favor_precision=(mode == "precision"), favor_recall=(mode == "recall"))
                if doc is None:
                    raise RuntimeError("no readable main text")
                d = doc.as_dict() if hasattr(doc, "as_dict") else dict(doc)
                body = d.get("text") or d.get("raw_text") or ""
                article = freeze_article(side, article_id, d.get("title") or "", body, cfg, url=url,
                    publisher=d.get("sitename") or d.get("hostname") or "",
                    publication_date=d.get("date") or "", source_mode="url_" + mode)
                if not article.failed:
                    return article
                errors.append(mode + ": " + article.extraction_error)
            except Exception as exc:
                errors.append(mode + ": " + str(exc))
        raise RuntimeError("; ".join(errors))
    except Exception as exc:
        return freeze_article(side, article_id, "", "", cfg, url=url, source_mode="url",
                              extraction_status="FAILED", extraction_error=f"{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------------------
# Model registry
# --------------------------------------------------------------------------------------

def _pkg_version(name: str) -> str:
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:
        return "not-installed"


def software_versions() -> Dict[str, str]:
    return {
        "python": platform.python_version(), "platform": platform.platform(),
        "numpy": _pkg_version("numpy"), "scipy": _pkg_version("scipy"), "pandas": _pkg_version("pandas"),
        "spacy": _pkg_version("spacy"), "torch": _pkg_version("torch"),
        "transformers": _pkg_version("transformers"), "sentence-transformers": _pkg_version("sentence-transformers"),
        "fastcoref": _pkg_version("fastcoref"),
        "trafilatura": _pkg_version("trafilatura"), "pipeline": PIPELINE_VERSION,
        "scoring_rules": SCORING_RULES_VERSION,
    }


def resolve_revision(model_id: str, requested: Optional[str], loaded_obj: Any = None) -> str:
    try:
        h = getattr(getattr(loaded_obj, "config", None), "_commit_hash", None)
        if h:
            return str(h)
    except Exception:
        pass
    if requested and re.fullmatch(r"[0-9a-f]{40}", str(requested)):
        return str(requested)
    try:
        from huggingface_hub import constants  # type: ignore
        ref = Path(constants.HF_HUB_CACHE) / ("models--" + model_id.replace("/", "--")) / "refs" / (requested or "main")
        if ref.exists():
            return ref.read_text().strip()
    except Exception:
        pass
    try:
        from huggingface_hub import HfApi  # type: ignore
        return str(HfApi().model_info(model_id, revision=requested).sha)
    except Exception:
        return str(requested or "unresolved")


class SentenceEncoder:
    def __init__(self, model_id: str, revision: Optional[str], device: str, normalize: bool = True):
        from sentence_transformers import SentenceTransformer  # type: ignore
        self.model_id, self.normalize = model_id, normalize
        self.model = SentenceTransformer(model_id, revision=revision, device=device)
        self.max_seq_length = int(getattr(self.model, "max_seq_length", 0) or 0)
        inner = None
        try:
            inner = getattr(self.model[0], "auto_model", None) or getattr(self.model[0], "model", None)
        except Exception:
            pass
        self.revision = resolve_revision(model_id, revision, inner)

    def encode(self, texts: Sequence[str], batch_size: int = 16) -> np.ndarray:
        if not texts:
            return np.zeros((0, 1), dtype=np.float32)
        emb = self.model.encode(list(texts), batch_size=batch_size, convert_to_numpy=True,
                                normalize_embeddings=self.normalize, show_progress_bar=False)
        return np.asarray(emb, dtype=np.float32)

    def describe(self) -> Dict[str, Any]:
        return {"model": self.model_id, "revision": self.revision, "max_seq_length": self.max_seq_length,
                "normalize_embeddings": self.normalize}


class PairClassifier:
    def __init__(self, model_id: str, revision: Optional[str], device: str, required: Sequence[str],
                 label_map: Optional[Dict[str, str]] = None, max_length: int = 256):
        import torch  # type: ignore
        from transformers import AutoModelForSequenceClassification, AutoTokenizer  # type: ignore
        self.torch = torch
        self.model_id, self.device, self.max_length = model_id, device, max_length
        self.tokenizer = AutoTokenizer.from_pretrained(model_id, revision=revision)
        self.model = AutoModelForSequenceClassification.from_pretrained(model_id, revision=revision).to(device)
        self.model.eval()
        self.revision = resolve_revision(model_id, revision, self.model)
        id2label = {int(k): str(v) for k, v in self.model.config.id2label.items()}
        if label_map:
            mapping = {int(k): str(v).lower() for k, v in label_map.items()}
        else:
            mapping = {}
            for idx, lab in id2label.items():
                l = lab.lower()
                for req in required:
                    if req[:5] in l:
                        mapping[idx] = req
        missing = [r for r in required if r not in mapping.values()]
        if missing:
            raise ModuleFailure("MODEL_LABEL_MAPPING_FAILED",
                                f"{model_id}: cannot map labels {missing} from id2label={id2label}")
        self.index_to_label = mapping
        self.raw_id2label = id2label

    def predict(self, firsts: Sequence[str], seconds: Sequence[str], batch_size: int = 16) -> List[Dict[str, float]]:
        out: List[Dict[str, float]] = []
        torch = self.torch
        for i in range(0, len(firsts), batch_size):
            enc = self.tokenizer(list(firsts[i:i + batch_size]), list(seconds[i:i + batch_size]),
                                 truncation=True, max_length=self.max_length, padding=True, return_tensors="pt")
            enc = {k: v.to(self.device) for k, v in enc.items()}
            with torch.no_grad():
                probs = torch.softmax(self.model(**enc).logits.float(), dim=-1).cpu().numpy()
            for row in probs:
                d = {lab: 0.0 for lab in set(self.index_to_label.values())}
                for idx, lab in self.index_to_label.items():
                    d[lab] += float(row[idx])
                out.append(d)
        return out

    def describe(self) -> Dict[str, Any]:
        return {"model": self.model_id, "revision": self.revision, "label_mapping": self.index_to_label,
                "raw_id2label": self.raw_id2label, "max_length": self.max_length}


class FastCorefAdapter:
    """Optional document-level coreference adapter using the official fastcoref API.

    The model returns character-span clusters over the original input string. These spans
    are retained as proposals and are never accepted as source identities without a unique,
    type-compatible actor mention and attribution-context checks.
    """

    def __init__(self, device: str, model_id: str = "biu-nlp/f-coref"):
        from fastcoref import FCoref  # type: ignore
        resolved_device = "cuda:0" if device == "cuda" else device
        self.model = FCoref(model_name_or_path=model_id, device=resolved_device)
        self.device = resolved_device
        self.model_id = str(model_id)

    def predict_clusters(self, text: str, max_tokens_in_batch: int = 4096) -> List[List[Tuple[int, int]]]:
        if not str(text or "").strip():
            return []
        preds = self.model.predict(texts=[text], max_tokens_in_batch=int(max_tokens_in_batch))
        if not preds:
            return []
        raw = preds[0].get_clusters(as_strings=False)
        clusters: List[List[Tuple[int, int]]] = []
        for cluster in raw or []:
            spans = []
            for item in cluster:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    a, b = int(item[0]), int(item[1])
                    if 0 <= a < b <= len(text):
                        spans.append((a, b))
            if len(spans) >= 2:
                clusters.append(spans)
        return clusters

    def describe(self) -> Dict[str, Any]:
        return {"model": self.model_id, "backend": "fastcoref.FCoref", "device": self.device,
                "package_version": _pkg_version("fastcoref"),
                "model_revision": "not exposed by FastCoref wrapper; cache/model snapshot should be frozen for release"}


class ModelRegistry:
    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        self._cache: Dict[str, Any] = {}
        dev = cfg["runtime"].get("device", "auto")
        if dev == "auto":
            try:
                import torch  # type: ignore
                dev = "cuda" if torch.cuda.is_available() else "cpu"
            except Exception:
                dev = "cpu"
        self.device = dev
        self._seed()

    def _seed(self) -> None:
        seed = int(self.cfg["runtime"].get("seed", 13))
        np.random.seed(seed)
        try:
            import random
            import torch  # type: ignore
            random.seed(seed)
            torch.manual_seed(seed)
        except Exception:
            pass

    def event_encoder(self) -> SentenceEncoder:
        c = self.cfg["event_alignment"]
        key = f"enc::{c['model']}::{c.get('model_revision')}"
        if key not in self._cache:
            self._cache[key] = SentenceEncoder(c["model"], c.get("model_revision"), self.device, c.get("normalize_embeddings", True))
        return self._cache[key]

    def similarity_encoder(self) -> SentenceEncoder:
        c = self.cfg["similarity_model"]
        key = f"enc::{c['model']}::{c.get('model_revision')}"
        if key not in self._cache:
            self._cache[key] = SentenceEncoder(c["model"], c.get("model_revision"), self.device, c.get("normalize_embeddings", True))
        return self._cache[key]

    def absa(self) -> PairClassifier:
        c = self.cfg["D2"]
        key = f"absa::{c['model']}"
        if key not in self._cache:
            self._cache[key] = PairClassifier(c["model"], c.get("model_revision"), self.device,
                                              ["positive", "negative", "neutral"], c.get("label_map"), int(c["max_length"]))
        return self._cache[key]

    def nli(self) -> PairClassifier:
        c = self.cfg["D3"]
        key = f"nli::{c['model']}"
        if key not in self._cache:
            self._cache[key] = PairClassifier(c["model"], c.get("model_revision"), self.device,
                                              ["entailment", "neutral", "contradiction"], c.get("label_map"), int(c["max_length"]))
        return self._cache[key]

    def coref(self) -> Optional[FastCorefAdapter]:
        c = self.cfg["shared_nlp"]
        if not bool(c.get("fastcoref_enabled", False)):
            return None
        key = f"coref::{c.get('fastcoref_model', 'biu-nlp/f-coref')}"
        if key in self._cache:
            return self._cache[key]
        try:
            adapter = FastCorefAdapter(self.device, str(c.get("fastcoref_model", "biu-nlp/f-coref")))
            self._cache[key] = adapter
            return adapter
        except Exception as exc:
            # Coreference is an optional enhancement. Keep the deterministic fallback alive,
            # but make the missing/failed model explicit in the run evidence.
            self._cache[key] = None
            self._cache[f"{key}::error"] = f"{type(exc).__name__}: {exc}"
            return None

    def spacy(self):
        name = self.cfg["shared_nlp"]["spacy_model"]
        key = f"spacy::{name}"
        if key not in self._cache:
            import spacy  # type: ignore
            loaded = spacy.load(name)
            expected_version = self.cfg["shared_nlp"].get("model_package_version")
            actual_version = str(getattr(loaded, "meta", {}).get("version", ""))
            if expected_version and actual_version != str(expected_version):
                raise ModuleFailure(SHARED_NLP_FAILED,
                                    f"spaCy model package version mismatch: pinned={expected_version}, runtime={actual_version}")
            self._cache[key] = loaded
        return self._cache[key]

    def loaded_descriptions(self) -> Dict[str, Any]:
        out = {}
        for k, v in self._cache.items():
            if hasattr(v, "describe"):
                out[k] = v.describe()
            elif k.startswith("spacy::"):
                meta = getattr(v, "meta", {})
                out[k] = {"name": f"{meta.get('lang')}_{meta.get('name')}", "version": meta.get("version"),
                          "pipeline": list(getattr(v, "pipe_names", []))}
            elif k.endswith("::error"):
                out[k] = {"status": "UNAVAILABLE", "error": v}
        return out


# --------------------------------------------------------------------------------------
# Dataset loading & configuration validation
# --------------------------------------------------------------------------------------

COLUMN_ALIASES = {
    "pair_id": ["pair_id", "pairid", "id", "event_id", "eventid", "pair"],
    "url_a": ["article_a_url", "url_a", "a_url", "link_a", "article_a_link", "article_1_url", "url1", "url_1"],
    "url_b": ["article_b_url", "url_b", "b_url", "link_b", "article_b_link", "article_2_url", "url2", "url_2"],
    "text_a": ["article_a_text", "text_a", "a_text", "body_a", "article_a_body", "article_a_content", "content_a", "article_a_full_text"],
    "text_b": ["article_b_text", "text_b", "b_text", "body_b", "article_b_body", "article_b_content", "content_b", "article_b_full_text"],
    "title_a": ["article_a_title", "title_a", "headline_a", "article_a_headline", "a_title", "a_headline"],
    "title_b": ["article_b_title", "title_b", "headline_b", "article_b_headline", "b_title", "b_headline"],
    "outlet_a": ["article_a_outlet", "outlet_a", "publisher_a", "source_a", "article_a_publisher", "article_a_source", "newspaper_a"],
    "outlet_b": ["article_b_outlet", "outlet_b", "publisher_b", "source_b", "article_b_publisher", "article_b_source", "newspaper_b"],
    "date_a": ["article_a_date", "date_a", "publication_date_a", "article_a_publication_date", "a_date", "published_a"],
    "date_b": ["article_b_date", "date_b", "publication_date_b", "article_b_publication_date", "b_date", "published_b"],
    "status_a": ["article_a_extraction_status", "extraction_status_a", "a_extraction_status", "status_a", "article_a_status"],
    "status_b": ["article_b_extraction_status", "extraction_status_b", "b_extraction_status", "status_b", "article_b_status"],
    "status_pair": ["pair_extraction_status", "pair_status", "extraction_status"],
    "label": ["same_event_label", "same_event_label_0_1", "same_event", "label", "same_event_0_1", "is_same_event"],
}
OK_STATUS_VALUES = {"ok", "success", "succeeded", "extracted", "true", "1", "yes", "", "nan", "none"}


def _norm_col(c: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", str(c).strip().lower())).strip("_")


def resolve_columns(df) -> Dict[str, Optional[str]]:
    normed = {_norm_col(c): c for c in df.columns}
    out: Dict[str, Optional[str]] = {}
    for key, aliases in COLUMN_ALIASES.items():
        out[key] = None
        for a in aliases:
            if a in normed:
                out[key] = normed[a]
                break
        if out[key] is None and key == "label":
            for n, orig in normed.items():
                if n.startswith("same_event"):
                    out[key] = orig
                    break
    return out


def load_tables(paths: Sequence[str]):
    import pandas as pd  # type: ignore
    frames = []
    for p in paths:
        path = Path(p)
        if path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
            sheets = pd.read_excel(path, sheet_name=None)
            for sname, sdf in sheets.items():
                if sdf.empty:
                    continue
                sdf = sdf.copy()
                sdf["source_file"] = f"{path.name}::{sname}"
                frames.append(sdf)
        elif path.suffix.lower() in {".csv", ".tsv"}:
            sdf = pd.read_csv(path, sep="\t" if path.suffix.lower() == ".tsv" else ",")
            sdf["source_file"] = path.name
            frames.append(sdf)
        elif path.suffix.lower() in {".json", ".jsonl"}:
            sdf = pd.read_json(path, lines=path.suffix.lower() == ".jsonl")
            sdf["source_file"] = path.name
            frames.append(sdf)
        else:
            raise ValueError(f"Unsupported input file type: {path}")
    if not frames:
        raise ValueError("No rows found in the input files.")
    return pd.concat(frames, ignore_index=True, sort=False)


def _cell(row, col: Optional[str]) -> str:
    if col is None:
        return ""
    v = row.get(col, "")
    if v is None:
        return ""
    try:
        if isinstance(v, float) and math.isnan(v):
            return ""
    except Exception:
        pass
    return str(v).strip()


def resolve_event_threshold(cfg: Dict[str, Any], threshold_json: Optional[str] = None,
                             event_threshold: Optional[float] = None,
                             allow_unpinned_model: bool = False) -> Dict[str, Any]:
    cfg = copy.deepcopy(cfg)
    ea = cfg["event_alignment"]
    if threshold_json and event_threshold is not None:
        raise ValueError("Use either --threshold-json or --event-threshold, not both.")

    if threshold_json:
        path = Path(threshold_json)
        if not path.is_file():
            raise FileNotFoundError(f"Calibration JSON not found: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        block = data.get("event_alignment", data)
        thr = next((float(block[k]) for k in ("threshold", "selected_threshold", "best_threshold", "event_threshold")
                    if block.get(k) is not None), None)
        if thr is None or not 0.0 < thr < 1.0:
            raise ValueError(f"No valid threshold in {path}")

        model = block.get("model") or block.get("model_name")
        if model != ea["model"]:
            raise ValueError(f"Calibration model '{model}' differs from pipeline model '{ea['model']}'.")
        nw = block.get("lead_words") or block.get("n_words")
        if nw is None or int(nw) != int(ea["n_words"]):
            raise ValueError(f"Calibration must use exactly {ea['n_words']} body words; found {nw}.")
        if block.get("include_headline", False) is not False:
            raise ValueError("Calibration representation must exclude the headline.")
        if block.get("normalize_embeddings") is not True:
            raise ValueError("Calibration must use normalized embeddings.")
        if str(block.get("similarity", "")).lower() not in {"raw cosine", "cosine", "raw cosine similarity"}:
            raise ValueError("Calibration JSON does not declare raw cosine similarity.")
        revision = block.get("model_revision")
        if revision and not re.fullmatch(r"[0-9a-f]{40}", str(revision)):
            raise ValueError("Calibration model_revision must be a 40-character Hugging Face commit hash.")
        if not revision and not allow_unpinned_model:
            raise ValueError("Calibration JSON has no model_revision.")
        max_len = block.get("model_max_sequence_tokens")
        if max_len is None and not allow_unpinned_model:
            raise ValueError("Calibration JSON has no model_max_sequence_tokens.")

        calibration_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if cfg.get("model_revisions_pinned"):
            pinned_event_revision = ea.get("model_revision")
            if pinned_event_revision and revision and pinned_event_revision != revision:
                raise ValueError("Calibration model revision differs from the revision pinned in the configuration.")
            pinned_calibration_sha = ea.get("threshold_json_sha256")
            if pinned_calibration_sha and pinned_calibration_sha != calibration_sha:
                raise ValueError("Calibration JSON has changed since model/config pinning.")
            pinned_threshold = ea.get("threshold")
            if pinned_threshold is not None and not math.isclose(float(pinned_threshold), thr, rel_tol=0, abs_tol=1e-12):
                raise ValueError("Calibrated threshold differs from the threshold pinned in the configuration.")

        ea["threshold"] = thr
        ea["threshold_source"] = f"{path.name} (calibrated by NDS_Threshold_Calibration_Final.py)"
        ea["threshold_json_path"] = str(path.resolve())
        ea["threshold_json_sha256"] = calibration_sha
        ea["model_revision"] = revision
        ea["calibration_model_revision"] = revision
        ea["calibration_max_sequence_tokens"] = int(max_len) if max_len is not None else None
        for k in ("validation_f1", "validation_precision", "validation_recall", "usable_pairs",
                  "excluded_pairs", "usable_label_counts", "calibration_dataset_sha256", "calibration_timestamp_utc"):
            if k in block:
                ea.setdefault("calibration_metrics", {})[k] = block[k]

    elif event_threshold is not None:
        if not 0.0 < float(event_threshold) < 1.0:
            raise ValueError("--event-threshold must be between 0 and 1.")
        if not allow_unpinned_model:
            raise ValueError("Numeric event-threshold overrides are for sensitivity/debug runs only; pass --allow-provisional.")
        ea["threshold"] = float(event_threshold)
        ea["threshold_source"] = f"UNVALIDATED sensitivity override ({float(event_threshold):.4f})"
        ea["model_revision"] = None
        ea["calibration_model_revision"] = None
        ea["calibration_max_sequence_tokens"] = None
    else:
        raise ValueError("A calibrated threshold is required. Supply --threshold-json or --event-threshold with --allow-provisional.")

    return cfg


def validate_task_configuration(cfg: Dict[str, Any], allow_provisional: bool = False) -> None:
    comp = cfg.get("composite", {})
    if comp.get("partial_enabled") is not True:
        raise ValueError("v1.11.0 requires the documented partial-composite policy to be explicitly enabled.")
    if int(comp.get("minimum_dimensions_for_partial", 0)) != 2:
        raise ValueError("composite.minimum_dimensions_for_partial must remain 2 in v1.11.0.")
    if comp.get("one_dimension_policy") != "DETECTION_ONLY":
        raise ValueError("composite.one_dimension_policy must be DETECTION_ONLY.")
    if comp.get("zero_dimensions_policy") != "UNAVAILABLE":
        raise ValueError("composite.zero_dimensions_policy must be UNAVAILABLE.")
    if int(comp.get("denominator_all_four", 0)) != 16 or int(comp.get("denominator_d2_na", 0)) != 12:
        raise ValueError("The original full-composite denominators must remain 16 and 12 for valid D2 N/A.")
    status = str(cfg.get("task_thresholds_status", "PROVISIONAL_UNVALIDATED")).upper()
    if status != "FROZEN" and not allow_provisional:
        raise ValueError(
            "Task-specific D1/D2/D3/D4 thresholds are PROVISIONAL_UNVALIDATED. Validate them on a "
            "labelled set, then freeze a versioned config (freeze-config --validation-report) before "
            "production scoring, or pass --allow-provisional for development runs."
        )
    if status == "FROZEN":
        if not str(cfg.get("task_thresholds_version") or "").strip():
            raise ValueError("A frozen configuration must include task_thresholds_version.")
        if not str(cfg.get("task_thresholds_note") or "").strip():
            raise ValueError("A frozen configuration must include task_thresholds_note.")
        if not cfg.get("model_revisions_pinned"):
            raise ValueError("Production configuration must pin model revisions.")
        calibration_fields = [
            ("event_alignment.threshold", cfg["event_alignment"].get("threshold")),
            ("event_alignment.threshold_json_sha256", cfg["event_alignment"].get("threshold_json_sha256")),
            ("event_alignment.calibration_model_revision", cfg["event_alignment"].get("calibration_model_revision")),
            ("event_alignment.calibration_max_sequence_tokens", cfg["event_alignment"].get("calibration_max_sequence_tokens")),
        ]
        missing_cal = [name for name, val in calibration_fields if val is None or str(val).strip() == ""]
        if missing_cal:
            raise ValueError("Frozen production config is missing calibrated event-alignment metadata: " + ", ".join(missing_cal))
        pinned_fields = [
            ("event_alignment.model_revision", cfg["event_alignment"].get("model_revision")),
            ("similarity_model.model_revision", cfg["similarity_model"].get("model_revision")),
            ("D2.model_revision", cfg["D2"].get("model_revision")),
            ("D3.model_revision", cfg["D3"].get("model_revision")),
            ("shared_nlp.model_package_version", cfg["shared_nlp"].get("model_package_version")),
        ]
        missing_pins = [name for name, val in pinned_fields if not str(val or "").strip()]
        if missing_pins:
            raise ValueError("Missing pinned model/package revisions: " + ", ".join(missing_pins))
        for name, val in pinned_fields[:4]:
            if not re.fullmatch(r"[0-9a-f]{40}", str(val)):
                raise ValueError(f"{name} is not pinned to a 40-character model commit hash: {val}")
        validation = cfg.get("task_thresholds_validation")
        if not isinstance(validation, dict) or not validation:
            raise ValueError(
                "A frozen configuration must include task_thresholds_validation with "
                "validated_at_utc, validation_dataset_sha256, validation_report and thresholds_sha256."
            )
        missing_val = [
            k for k in ("validated_at_utc", "validation_dataset_sha256", "validation_report", "thresholds_sha256",
                        "validation_report_sha256", "scoring_config_sha256")
            if not str(validation.get(k) or "").strip()
        ]
        if missing_val:
            raise ValueError("Incomplete task_thresholds_validation record: " + ", ".join(missing_val))
        if not re.fullmatch(r"[0-9a-f]{64}", str(validation["validation_dataset_sha256"])):
            raise ValueError("task_thresholds_validation.validation_dataset_sha256 must be a 64-character SHA-256.")
        if not re.fullmatch(r"[0-9a-f]{64}", str(validation["validation_report_sha256"])):
            raise ValueError("task_thresholds_validation.validation_report_sha256 must be a 64-character SHA-256.")
        if validation["scoring_config_sha256"] != scoring_config_sha256(cfg):
            raise ValueError("The current non-alignment scoring configuration differs from the evaluated one.")
        expected_threshold_sha = task_thresholds_sha256(cfg)
        if str(validation["thresholds_sha256"]) != expected_threshold_sha:
            raise ValueError(
                "Frozen threshold block does not match the validated block (D1/D2/D3/D4 thresholds "
                "changed after validation); re-run the validation and freeze again."
            )

    checks = [
        ("D1.within_article_merge_threshold", cfg["D1"]["within_article_merge_threshold"]),
        ("D1.issue_match_threshold", cfg["D1"]["issue_match_threshold"]),
        ("D1.context_min_lemma_overlap", cfg["D1"]["context_min_lemma_overlap"]),
        ("D2.identity_min_event_overlap", cfg["D2"]["identity_min_event_overlap"]),
        ("D3.entailment_min", cfg["D3"]["entailment_min"]),
        ("D3.contradiction_min", cfg["D3"]["contradiction_min"]),
        ("D3.outcome_match_threshold", cfg["D3"]["outcome_match_threshold"]),
        ("D3.outcome_match_high_semantic_threshold", cfg["D3"]["outcome_match_high_semantic_threshold"]),
        ("D3.outcome_match_min_token_overlap", cfg["D3"]["outcome_match_min_token_overlap"]),
        ("D3.distinct_outcome_max_similarity", cfg["D3"]["distinct_outcome_max_similarity"]),
        ("D3.cause_match_threshold", cfg["D3"]["cause_match_threshold"]),
        ("D3.within_article_outcome_match_threshold", cfg["D3"]["within_article_outcome_match_threshold"]),
        ("D4.role_match_threshold", cfg["D4"]["role_match_threshold"]),
        ("D4.role_context_min_similarity", cfg["D4"]["role_context_min_similarity"]),
        ("D4.role_context_strong_similarity", cfg["D4"]["role_context_strong_similarity"]),
    ]
    for name, value in checks:
        value = float(value)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ValueError(f"Invalid {name}: expected a finite value between 0 and 1.")
    wd = float(cfg["D4"]["descriptor_weight"])
    wc = float(cfg["D4"]["description_weight"])
    if not math.isfinite(wd + wc) or wd < 0 or wc < 0 or wd + wc <= 0:
        raise ValueError("D4 descriptor/description weights must be non-negative and sum to a positive value.")
    if not (cfg["D3"]["distinct_outcome_max_similarity"] < cfg["D3"]["outcome_match_threshold"]
            <= cfg["D3"]["outcome_match_high_semantic_threshold"]):
        raise ValueError("D3 outcome cutoffs must satisfy distinct < match <= high.")
    if cfg["D4"]["role_context_min_similarity"] > cfg["D4"]["role_context_strong_similarity"]:
        raise ValueError("D4 role context thresholds must satisfy minimum <= strong.")
    for section, key in (("D1", "developed_clause_min_words"), ("D4", "role_context_min_shared_terms")):
        if type(cfg[section][key]) is not int or cfg[section][key] < 1:
            raise ValueError(f"{section}.{key} must be a positive integer.")
    if float(cfg["D2"]["scale_multiplier"]) != 2.0:
        raise ValueError("D2.scale_multiplier must remain 2 for the prescribed continuous 0–4 score.")
    if int(cfg["D3"]["score4_min_claim_strength"]) < 1:
        raise ValueError("D3 score4_min_claim_strength must be a positive integer.")
    if int(cfg["D1"]["multiple_passing_min_count_for_score_2"]) < 2:
        raise ValueError("D1 multiple-passing policy must trigger at two or more issues.")


# --------------------------------------------------------------------------------------
# Stage 2 - Event alignment gate
# --------------------------------------------------------------------------------------

def calculate_event_similarity(A: Article, B: Article, cfg: Dict[str, Any], registry: ModelRegistry) -> Dict[str, Any]:
    ea = cfg["event_alignment"]
    rec: Dict[str, Any] = {
        "model": ea["model"], "representation": ea["representation"], "n_words": ea["n_words"],
        "include_headline": False, "threshold": ea.get("threshold"),
        "threshold_source": ea.get("threshold_source"), "similarity": None,
        "status": ALIGNMENT_UNAVAILABLE, "failed": True,
    }
    try:
        if ea.get("threshold") is None:
            raise RuntimeError("frozen threshold not loaded")
        n = int(ea["n_words"])
        src_a = A.raw_body if ea.get("input_text") == "raw_body_as_in_find_threshold" and A.raw_body else A.body
        src_b = B.raw_body if ea.get("input_text") == "raw_body_as_in_find_threshold" and B.raw_body else B.body
        ra, rb = first_n_words(src_a, n), first_n_words(src_b, n)
        if not ra or not rb:
            raise RuntimeError("empty first-200-word representation")
        enc = registry.event_encoder()
        expected_revision = ea.get("calibration_model_revision")
        if expected_revision and enc.revision != expected_revision:
            raise RuntimeError(f"Event model revision mismatch: calibration={expected_revision}, runtime={enc.revision}")
        expected_max = ea.get("calibration_max_sequence_tokens")
        if expected_max is not None and enc.max_seq_length != int(expected_max):
            raise RuntimeError(f"Event model max sequence length mismatch: calibration={expected_max}, runtime={enc.max_seq_length}")
        e = enc.encode([ra, rb], 2)
        sim = float(np.clip(np.dot(e[0], e[1]), -1.0, 1.0))
        if not math.isfinite(sim):
            raise RuntimeError("non-finite similarity")
        rec.update({
            "similarity": round(sim, 6), "model_revision": enc.revision, "max_seq_length": enc.max_seq_length,
            "failed": False, "input_word_counts": {"A": word_count(ra), "B": word_count(rb)},
            "input_text": ea.get("input_text"), "decision_rule": ea.get("decision_rule"),
        })
        rec["status"] = EVENT_ALIGNMENT_PASS if sim >= float(ea["threshold"]) else REJECTED_ALIGNMENT_BELOW_THRESHOLD
    except Exception as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"
    return rec


# --------------------------------------------------------------------------------------
# Stage 3 - Shared NLP evidence
# --------------------------------------------------------------------------------------

@dataclass
class Sent:
    sid: str
    pid: str
    field: str
    base: int
    span: Any
    start: int
    end: int
    text: str
    order: int
    para_index: int
    is_headline: bool
    is_lead: bool
    in_opening: bool
    quote_ranges: List[Tuple[int, int]] = field(default_factory=list)

    @property
    def n_tokens(self) -> int:
        return len(self.span)


@dataclass
class Evidence:
    side: str
    article: Article
    sentences: List[Sent] = field(default_factory=list)
    quotes: List[Dict[str, Any]] = field(default_factory=list)
    attributions: List[Dict[str, Any]] = field(default_factory=list)
    actors: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    mentions: List[Dict[str, Any]] = field(default_factory=list)
    descriptors: Dict[str, str] = field(default_factory=dict)
    status: str = "OK"
    error: str = ""
    stats: Dict[str, Any] = field(default_factory=dict)

    def field_text(self, fld: str) -> str:
        return self.article.headline if fld == "headline" else self.article.body

    def span_record(self, s: Sent, start: int, end: int, kind: str, **extra) -> Dict[str, Any]:
        txt = self.field_text(s.field)[start:end]
        return {
            "article": self.side, "field": s.field, "paragraph_id": s.pid, "sentence_id": s.sid,
            "char_start": int(start), "char_end": int(end), "text": txt, "kind": kind,
            "extractor": f"spacy:{PIPELINE_VERSION}", **extra,
        }

    def sent_by_id(self) -> Dict[str, Sent]:
        return {s.sid: s for s in self.sentences}


def tok_range(tokens: Iterable[Any], base: int) -> Tuple[int, int]:
    toks = list(tokens)
    return base + min(t.idx for t in toks), base + max(t.idx + len(t.text) for t in toks)


def strip_titles(tokens: List[str]) -> List[str]:
    out = list(tokens)
    while out and out[0].lower().rstrip(".") in TITLE_TOKENS:
        out = out[1:]
    return out


def acronym_of(name: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z&'-]*", name) if w.lower() not in {"of", "and", "the", "for", "in", "on", "&"}]
    return "".join(w[0].upper() for w in words) if len(words) >= 2 else ""


class LexicalTyper:
    AGENT_ROOTS = {"person.n.01", "social_group.n.01", "people.n.01"}
    DOCUMENT_ROOTS = {
        "document.n.01", "written_communication.n.01", "statement.n.01", "report.n.01",
        "record.n.07", "data.n.01", "information.n.01", "evidence.n.01", "message.n.02",
    }

    def __init__(self, k: int = 3):
        self.k = int(k)
        self._cache: Dict[str, Dict[str, Any]] = {}
        try:
            import nltk  # type: ignore
            from nltk.corpus import wordnet as wn  # type: ignore
            try:
                wn.synsets("worker")
            except LookupError:
                nltk.download("wordnet", quiet=True)
                nltk.download("omw-1.4", quiet=True)
                wn.synsets("worker")
            self.wn = wn
        except Exception as exc:
            raise ModuleFailure(
                SHARED_NLP_FAILED,
                f"WordNet unavailable ({type(exc).__name__}: {exc}); pip install nltk and run nltk.download('wordnet')",
            )

    def classify(self, lemma: str) -> Dict[str, Any]:
        w = str(lemma or "").strip().lower().replace(" ", "_")
        if w in self._cache:
            return self._cache[w]
        syns = self.wn.synsets(w, pos=self.wn.NOUN)
        if not syns:
            base = self.wn.morphy(w, self.wn.NOUN)
            syns = self.wn.synsets(base, pos=self.wn.NOUN) if base else []
        senses = []
        for sy in syns[: self.k]:
            hyp = {h.name() for path in sy.hypernym_paths() for h in path}
            senses.append("agent" if hyp & self.AGENT_ROOTS else "document" if hyp & self.DOCUMENT_ROOTS else "other")
        out = {
            "lemma": w, "in_wordnet": bool(syns), "senses": senses,
            "first_sense": senses[0] if senses else "unknown",
            "any_agent": "agent" in senses, "any_document": "document" in senses,
        }
        out["class"] = (
            "unknown" if not senses
            else "agent" if out["first_sense"] == "agent"
            else "document" if out["first_sense"] == "document"
            else "agent" if out["any_agent"]
            else "document" if out["any_document"]
            else "other"
        )
        self._cache[w] = out
        return out

    PERSON_ROOTS = {"person.n.01"}
    GROUP_ROOTS = {"social_group.n.01", "people.n.01"}

    def semantic_class(self, lemma: str) -> str:
        """Coarse noun class used only for pronoun-antecedent compatibility.

        Returns person | group | document | other | unknown. The first of the first k WordNet
        senses that falls in a person, group/organisation or document hierarchy decides, so
        'minister' -> person, 'bank' -> group (sense 2), 'police' -> group, 'report' -> document.
        """
        w = str(lemma or "").strip().lower().replace(" ", "_")
        key = "sem::" + w
        if key in self._cache:
            return self._cache[key]["v"]
        syns = self.wn.synsets(w, pos=self.wn.NOUN)
        if not syns:
            base = self.wn.morphy(w, self.wn.NOUN)
            syns = self.wn.synsets(base, pos=self.wn.NOUN) if base else []
        result = "unknown" if not syns else "other"
        for sy in syns[: self.k]:
            hyp = {h.name() for path in sy.hypernym_paths() for h in path}
            if hyp & self.PERSON_ROOTS:
                result = "person"
                break
            if hyp & self.GROUP_ROOTS:
                result = "group"
                break
            if hyp & self.DOCUMENT_ROOTS:
                result = "document"
                break
        self._cache[key] = {"v": result}
        return result


AGENTIVE_DEPS = {"nsubj", "poss"}
INHERITED_SPEAKER_KEYS = (
    "speaker_surface", "speaker_char_start", "speaker_char_end", "speaker_head", "speaker_lemma",
    "speaker_kind", "speaker_actor_id", "speaker_identity", "speaker_eligible",
    "speaker_eligibility_basis", "speaker_lexical_class", "descriptor", "speaker_sid", "speaker_head_i",
    "speaker_head_char",
)


def _is_agentive(tok) -> bool:
    return tok.dep_ in AGENTIVE_DEPS or (tok.dep_ == "pobj" and tok.head.lower_ == "by")


def mark_multparagraph_quote_continuations(ev: Evidence) -> None:
    """Recognize the common convention of reopening a continuing quotation at each paragraph.

    This only links consecutive body paragraphs when the next paragraph begins with a quote
    marker and the previous paragraph ended with an unmatched quote. It does not carry a
    speaker across unrelated paragraphs.
    """
    quotes_by_para: Dict[str, List[Dict[str, Any]]] = {}
    for quote in ev.quotes:
        if quote.get("field") == "body":
            quotes_by_para.setdefault(str(quote.get("paragraph_id")), []).append(quote)
    open_quote: Optional[Dict[str, Any]] = None
    for index, paragraph in enumerate(ev.article.paragraphs):
        pid = str(paragraph.get("paragraph_id"))
        current = sorted(quotes_by_para.get(pid, []), key=lambda q: int(q.get("char_start", 0)))
        if open_quote is not None and not current:
            # The continuation convention only applies to the immediately following paragraph.
            open_quote = None
        if open_quote is not None and current:
            first = current[0]
            local_start = int(first.get("char_start", 0)) - int(paragraph.get("char_start", 0))
            prefix = str(paragraph.get("text", ""))[:max(0, local_start)]
            starts_as_continuation = (local_start >= 0 and not prefix.strip())
            if starts_as_continuation:
                # The prior paragraph's open quote is continued and closed by this segment
                # (or continues further if this paragraph is also unmatched).
                open_quote["unclosed"] = False
                first["continuation"] = True
                first["continuation_of_char_start"] = int(open_quote["char_start"])
                open_quote = first if bool(first.get("unclosed")) else None
            else:
                # No explicit continuation marker: do not infer a cross-paragraph speaker.
                open_quote = None
        if open_quote is None:
            unmatched = [q for q in current if bool(q.get("unclosed"))]
            if unmatched:
                open_quote = unmatched[-1]


class SharedNLP:
    def __init__(self, cfg: Dict[str, Any], registry: ModelRegistry):
        self.cfg, self.registry = cfg, registry
        self.c = cfg["shared_nlp"]
        self._typer: Optional[LexicalTyper] = None

    @property
    def typer(self) -> LexicalTyper:
        if self._typer is None:
            self._typer = LexicalTyper(int(self.c.get("wordnet_senses_considered", 3)))
        return self._typer

    def is_actor_noun(self, tok) -> Tuple[bool, str]:
        """Open-vocabulary actor noun test without over-triggering inanimate polysemous nouns."""
        info = self.typer.classify(tok.lemma_.lower())
        if info["first_sense"] == "agent":
            return True, "wordnet_first_sense_agent"
        senses = info["senses"]
        if senses and senses.count("agent") * 2 > len(senses):
            return True, "wordnet_majority_agent_senses"
        # Require first_sense == "agent" or strict majority of top senses to prevent
        # inanimate nouns with a secondary person/group synset ("case", "house") from matching.
        return False, ""

    @staticmethod
    def paragraph_quotes(text: str, headline: bool = False) -> List[Tuple[int, int, bool]]:
        out: List[Tuple[int, int, bool]] = []
        idx = [m.start() for m in re.finditer('"', text)]
        for i in range(0, len(idx) - 1, 2):
            out.append((idx[i], idx[i + 1] + 1, False))
        if len(idx) % 2 == 1:
            out.append((idx[-1], len(text), True))
        if headline:
            for m in re.finditer(r"(?<![\w])'([^']{3,}?)'(?![\w])", text):
                out.append((m.start(), m.end(), False))
        return out

    def process(self, art: Article) -> Evidence:
        ev = Evidence(side=art.side, article=art)
        try:
            nlp = self.registry.spacy()
            fields: List[Tuple[str, str, int, int]] = []
            if art.headline:
                fields.append(("headline", art.headline, 0, -1))
            for p in art.paragraphs:
                fields.append(("body", p["text"], p["char_start"], p["index"]))
            docs = list(nlp.pipe([f[1] for f in fields]))
            lead_paras = {0}
            if art.paragraphs and word_count(art.paragraphs[0]["text"]) < int(self.c["lead_min_words"]) and len(art.paragraphs) > 1:
                lead_paras = {0, 1}
            opening = set(range(int(self.c["opening_paragraphs"])))
            order = 0
            for (fld, text, base, pidx), doc in zip(fields, docs):
                pid = "H" if fld == "headline" else art.paragraphs[pidx]["paragraph_id"]
                qranges = self.paragraph_quotes(text, headline=(fld == "headline"))
                for q in qranges:
                    ev.quotes.append({
                        "field": fld, "paragraph_id": pid, "char_start": base + q[0], "char_end": base + q[1],
                        "unclosed": q[2], "text": text[q[0]:q[1]], "words": word_count(text[q[0]:q[1]]),
                    })
                for si, sent in enumerate(doc.sents):
                    if not sent.text.strip():
                        continue
                    s_start, s_end = base + sent.start_char, base + sent.end_char
                    qr = [(max(base + a, s_start), min(base + b, s_end)) for a, b, _ in qranges
                          if base + a < s_end and base + b > s_start]
                    ev.sentences.append(Sent(
                        sid=f"{pid}.S{si + 1}", pid=pid, field=fld, base=base, span=sent, start=s_start, end=s_end,
                        text=sent.text, order=order, para_index=pidx, is_headline=(fld == "headline"),
                        is_lead=(fld == "body" and pidx in lead_paras), in_opening=(fld == "headline" or pidx in opening),
                        quote_ranges=qr,
                    ))
                    order += 1
            mark_multparagraph_quote_continuations(ev)
            self._actors(ev)
            self._build_d4_entity_aliases(ev)
            self._apply_fastcoref(ev)
            self._attributions(ev)
            ev.stats["d3_outcome_context_window_sentences"] = int(self.cfg.get("D3", {}).get("outcome_context_window_sentences", 2))
            ev.stats.update({
                "n_sentences": len(ev.sentences), "n_paragraphs": len(art.paragraphs),
                "n_quotes": len(ev.quotes), "n_attributions": len(ev.attributions),
                "n_actors": len(ev.actors), "n_mentions": len(ev.mentions),
            })
        except ModuleFailure as exc:
            ev.status, ev.error = "FAILED", exc.message
        except Exception as exc:
            ev.status, ev.error = "FAILED", f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"
        return ev

    ORG_NAME_WORDS = {
        "association", "bank", "ministry", "department", "division", "committee", "commission", "council",
        "company", "corporation", "limited", "ltd", "group", "party", "league", "authority", "board", "agency",
        "university", "college", "school", "hospital", "fund", "union", "federation", "society", "directorate",
        "organisation", "organization", "institute", "forum", "platform", "government", "court", "police",
    }

    def _org_label_is_person(self, ent) -> bool:
        """The small spaCy model often labels a personal name as ORG. Re-type it as PERSON only on
        explicit grammatical evidence: a multi-token name with no organisation word that has an
        appositive headed by a person noun ("Khandoker Rafiqul Islam, president of ...")."""
        if len(ent) < 2 or any(t.lower_ in self.ORG_NAME_WORDS for t in ent):
            return False
        for c in ent.root.children:
            if c.dep_ == "appos" and c.i > ent.end - 1 and c.pos_ == "NOUN" \
                    and self.typer.semantic_class(c.lemma_.lower()) == "person":
                return True
        return False

    def _actors(self, ev: Evidence) -> None:
        raw: List[Dict[str, Any]] = []
        for s in ev.sentences:
            ent_tok = set()
            for ent in s.span.ents:
                label = ent.label_
                if label not in {"PERSON", "ORG", "NORP", "GPE"}:
                    continue
                if label in {"ORG", "NORP"} and self._org_label_is_person(ent):
                    label = "PERSON"
                if label == "GPE":
                    if not self.c.get("include_gpe_actors_when_agentive", True):
                        continue
                    if ent.root.dep_ not in {"nsubj", "nsubjpass", "poss", "agent"}:
                        continue
                toks = [t.text for t in ent if t.dep_ != "case" and t.text not in {"'s", "'"}]
                toks = strip_titles(toks) if label == "PERSON" else [t for t in toks if t.lower() != "the"]
                if not toks:
                    continue
                surface_s, surface_e = tok_range([t for t in ent if t.text not in {"'s", "'"}] or list(ent), s.base)
                raw.append({
                    "type": label, "key": norm_key(" ".join(toks)),
                    "surface": ev.field_text(s.field)[surface_s:surface_e],
                    "sid": s.sid, "start": surface_s, "end": surface_e, "head_i": ent.root.i, "sent": s,
                })
                ent_tok.update(t.i for t in ent)
            for t in s.span:
                if t.i in ent_tok or t.pos_ not in {"NOUN", "PROPN"}:
                    continue
                lem = t.lemma_.lower()
                ok, how = self.is_actor_noun(t)
                if not ok:
                    continue
                if t.dep_ == "compound" and t.head.pos_ in {"NOUN", "PROPN"} and t.head.i not in ent_tok \
                        and self.is_actor_noun(t.head)[0]:
                    continue
                comps = []
                stack = [c for c in t.children if c.dep_ == "compound"]
                while stack:
                    c = stack.pop()
                    if c.i in ent_tok or c.pos_ not in {"NOUN", "PROPN"}:
                        continue
                    comps.append(c)
                    stack.extend(cc for cc in c.children if cc.dep_ == "compound")
                comps.sort(key=lambda x: x.i)
                toks = comps + [t]
                key = norm_key(" ".join([c.lemma_.lower() for c in comps] + [lem]))
                a, b = tok_range(toks, s.base)
                raw.append({
                    "type": "COLLECTIVE", "key": key, "surface": ev.field_text(s.field)[a:b],
                    "sid": s.sid, "start": a, "end": b, "head_i": t.i, "sent": s, "detection": how,
                })
        persons_multi = {r["key"] for r in raw if r["type"] == "PERSON" and len(r["key"].split()) >= 2}
        orgs_multi = {r["key"] for r in raw if r["type"] in {"ORG", "GPE", "NORP"} and len(r["key"].split()) >= 2}
        coll_multi = {r["key"] for r in raw if r["type"] == "COLLECTIVE" and len(r["key"].split()) >= 2}
        acr_map: Dict[str, set] = {}
        for k in orgs_multi:
            ac = acronym_of(k)
            if ac:
                acr_map.setdefault(ac.lower(), set()).add(k)
        for m in re.finditer(r"([A-Z][\w&'-]+(?:\s+(?:of|and|for|the|[A-Z][\w&'-]+))+)\s+\(([A-Z]{2,})\)", ev.article.body):
            acr_map.setdefault(m.group(2).lower(), set()).add(norm_key(m.group(1)))
        for r in raw:
            k, typ = r["key"], r["type"]
            canon_key, method = k, "exact"
            if typ == "PERSON" and len(k.split()) == 1:
                cands = {p for p in persons_multi if p.split()[-1] == k}
                if len(cands) == 1:
                    canon_key, method = cands.pop(), "surname_unique"
            elif typ in {"ORG", "GPE", "NORP"} and len(k.split()) == 1 and k in acr_map and len(acr_map[k]) == 1:
                canon_key, method = next(iter(acr_map[k])), "acronym_unique"
            elif typ == "COLLECTIVE" and len(k.split()) == 1:
                cands = {c for c in coll_multi if c.split()[-1] == k}
                if len(cands) == 1:
                    canon_key, method = cands.pop(), "collective_head_unique"
            if typ in {"ORG", "NORP"} and len(k.split()) == 1 and canon_key == k and k not in acr_map:
                # The small spaCy model often labels a bare given name or surname ("Mahbubur") as ORG.
                # A single token equal to one token of exactly one multi-word PERSON is that person.
                name_cands = {p for p in persons_multi if k in p.split()}
                if len(name_cands) == 1:
                    canon_key, method, typ = name_cands.pop(), "person_name_token_unique_ner_org", "PERSON"
                    r["type"] = "PERSON"
            ctype = "PERSON" if typ == "PERSON" else ("COLLECTIVE" if typ == "COLLECTIVE" else "ORG")
            aid = f"{ctype}:{canon_key.replace(' ', '_')}"
            r["actor_id"], r["alias_method"] = aid, method
            actor = ev.actors.setdefault(aid, {
                "actor_id": aid, "type": ctype, "key": canon_key, "surface_forms": set(),
                "ner_labels": set(), "n_mentions": 0,
            })
            actor["surface_forms"].add(r["surface"])
            actor["ner_labels"].add(typ)
            actor["n_mentions"] += 1
            actor.setdefault("detection", set()).add(r.get("detection", f"NER {typ}"))
        for aid, a in ev.actors.items():
            a["surface_forms"] = sorted(a["surface_forms"])
            a["ner_labels"] = sorted(a["ner_labels"])
            a["detection"] = sorted(a.get("detection", set()))
            a["acronym"] = acronym_of(a["key"]).lower() if a["type"] != "PERSON" else ""
        for r in raw:
            s = r["sent"]
            head = s.span.doc[r["head_i"]]
            for ch in head.children:
                if ch.dep_ == "appos":
                    d0, d1 = tok_range(list(ch.subtree), s.base)
                    ev.descriptors.setdefault(r["actor_id"], ev.field_text(s.field)[d0:d1])
            if head.dep_ == "appos" and head.head.pos_ == "NOUN":
                ev.descriptors.setdefault(r["actor_id"], head.head.text)
            comps = [c for c in head.lefts if c.dep_ in {"compound", "amod"} and c.ent_type_ == "" and c.pos_ in {"NOUN", "ADJ"}]
            if comps and r["type"] == "PERSON":
                ev.descriptors.setdefault(r["actor_id"], " ".join(c.text for c in comps))
        for r in raw:
            ev.mentions.append({
                "actor_id": r["actor_id"], "surface": r["surface"], "sid": r["sid"],
                "char_start": r["start"], "char_end": r["end"], "head_i": r["head_i"],
                "alias_method": r["alias_method"], "type": r["type"],
                "detection": r.get("detection", f"NER {r['type']}"),
            })

    @staticmethod
    def _canonical_d4_identity(identity: str, alias_map: Dict[str, str]) -> str:
        current = str(identity or "")
        seen = set()
        while current in alias_map and current not in seen:
            seen.add(current)
            current = alias_map[current]
        return current

    def _build_d4_entity_aliases(self, ev: Evidence) -> None:
        """Build conservative article-local organisation aliases for D4 only.

        It maps explicit acronyms and unique role descriptions (e.g. 'the central bank')
        to a single named organisation. It does not merge two named organisations or alter
        D2/D3 actor identity matching.
        """
        alias_map: Dict[str, str] = {}
        orgs = {aid: a for aid, a in ev.actors.items() if a.get("type") == "ORG"}

        # Explicitly recorded acronym aliases (actor detection already enforces uniqueness).
        acr_to_orgs: Dict[str, set] = {}
        for aid, actor in orgs.items():
            ac = str(actor.get("acronym") or "").lower()
            # Only a multi-token expanded organisation name may be the target of an
            # acronym. A short-name actor such as "BB" must not also claim its own
            # acronym and make the explicit FULL NAME (BB) link appear ambiguous.
            expanded_key = norm_key(actor.get("key", ""))
            if ac and len(ac) >= 2 and len(expanded_key.split()) >= 2:
                acr_to_orgs.setdefault(ac, set()).add(aid)
        for aid, actor in ev.actors.items():
            key = norm_key(actor.get("key", ""))
            compact = re.sub(r"\s+", "", key)
            for ac, targets in acr_to_orgs.items():
                if compact == ac and len(targets) == 1:
                    alias_map[aid] = next(iter(targets))

        # Explicit FULL NAME (ABBR) links in the body, matching only names already found by NER.
        combined_text = (ev.article.headline + "\n\n" + ev.article.body).strip()
        for match in re.finditer(
            r"(?P<full>[A-Z][A-Za-z0-9&.'’-]*(?:\s+(?:of|and|for|the|[A-Z][A-Za-z0-9&.'’-]*)){1,7})\s*\((?P<abbr>[A-Z][A-Z0-9&.-]{1,9})\)",
            combined_text,
        ):
            full_key = norm_key(match.group("full"))
            full_ids = {aid for aid, actor in orgs.items() if norm_key(actor.get("key", "")) == full_key}
            if len(full_ids) != 1:
                continue
            target = next(iter(full_ids))
            abbr = norm_key(match.group("abbr"))
            for aid, actor in ev.actors.items():
                actor_key = re.sub(r"\s+", "", norm_key(actor.get("key", "")))
                if actor_key == abbr:
                    alias_map[aid] = target

        # Generic descriptions are canonicalised only when there is exactly one matching
        # named organisation in the whole article. No nearest-entity rule is used.
        # Keys are normalised text (spaces, not underscores).
        role_terms = {
            "central bank": {"bank"}, "bank": {"bank"}, "the bank": {"bank"},
            "ministry": {"ministry"}, "the ministry": {"ministry"},
            "government": {"government"}, "the government": {"government"},
            "police": {"police"}, "the police": {"police"},
            "authority": {"authority"}, "the authorities": {"authority"}, "authorities": {"authority"},
        }
        for aid, actor in ev.actors.items():
            if actor.get("type") not in {"COLLECTIVE", "ORG"}:
                continue
            key = norm_key(actor.get("key", ""))
            terms = role_terms.get(key)
            if not terms:
                continue
            targets = set()
            for org_id, org in orgs.items():
                org_key = norm_key(org.get("key", ""))
                surfaces = " ".join(norm_key(x) for x in org.get("surface_forms", []))
                if any(term in org_key.split() or term in surfaces.split() for term in terms):
                    targets.add(org_id)
            if len(targets) == 1 and aid not in targets:
                alias_map[aid] = next(iter(targets))

        ev.stats["d4_entity_aliases"] = {
            "mapping": alias_map,
            "mapping_count": len(alias_map),
            "policy": "explicit_acronym_or_unique_article_local_organization_role_only",
        }

    def _apply_fastcoref(self, ev: Evidence) -> None:
        """Run optional document-level FastCoref and retain exact body character spans."""
        cfg = self.c
        ev.stats["d4_fastcoref"] = {"enabled": bool(cfg.get("fastcoref_enabled", False)),
                                   "status": "NOT_RUN", "clusters": []}
        if not bool(cfg.get("fastcoref_enabled", False)):
            ev.stats["d4_fastcoref"]["status"] = "DISABLED"
            return
        text = str(ev.article.body or "")
        if not text.strip():
            ev.stats["d4_fastcoref"]["status"] = "NO_BODY_TEXT"
            return
        adapter = self.registry.coref()
        if adapter is None:
            key = f"coref::{cfg.get('fastcoref_model', 'biu-nlp/f-coref')}::error"
            ev.stats["d4_fastcoref"].update({"status": "UNAVAILABLE", "error": self.registry._cache.get(key, "FastCoref unavailable")})
            return
        try:
            clusters = adapter.predict_clusters(text, int(cfg.get("fastcoref_max_tokens_in_batch", 4096)))
            records = []
            for idx, cluster in enumerate(clusters, start=1):
                records.append({
                    "cluster_id": f"FC{idx}",
                    "mentions": [{"char_start": int(a), "char_end": int(b), "text": text[a:b]} for a, b in cluster],
                })
            ev.stats["d4_fastcoref"].update({"status": "OK", "clusters": records,
                                             "cluster_count": len(records), "mention_count": sum(len(x["mentions"]) for x in records),
                                             "model": adapter.describe()})
        except Exception as exc:
            ev.stats["d4_fastcoref"].update({"status": "FAILED", "error": f"{type(exc).__name__}: {exc}"})

    def _fastcoref_speaker_antecedent(self, ev: Evidence, attribution: Dict[str, Any], pclass: str
                                      ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """Resolve a speaker pronoun only through a coreference cluster containing one
        compatible, article-identified actor. FastCoref is a proposal source, not authority.
        """
        # Coreference coordinates are body-relative. Headline offsets must never be
        # intersected with a body cluster even when the integer offsets coincide.
        speaker_sent = ev.sent_by_id().get(attribution.get("speaker_sid") or attribution.get("sid"))
        if speaker_sent is None or speaker_sent.field != "body":
            return None, {"decision": "speaker_not_in_body"}
        fc = ev.stats.get("d4_fastcoref", {})
        if fc.get("status") != "OK":
            return None, {"decision": "coreference_model_unavailable"}
        pron_a = int(attribution.get("speaker_char_start", -1))
        pron_b = int(attribution.get("speaker_char_end", pron_a))
        if pron_a < 0 or pron_b <= pron_a:
            return None, {"decision": "pronoun_offsets_missing"}
        sent_by_id = ev.sent_by_id()
        alias_map = (ev.stats.get("d4_entity_aliases") or {}).get("mapping", {})
        matched_clusters = []
        for cluster in fc.get("clusters", []):
            mentions = cluster.get("mentions", [])
            pron_match = [m for m in mentions if int(m["char_start"]) < pron_b and int(m["char_end"]) > pron_a]
            if not pron_match:
                continue
            actor_candidates: Dict[str, Dict[str, Any]] = {}
            for cm in mentions:
                ca, cb = int(cm["char_start"]), int(cm["char_end"])
                for mention in ev.mentions:
                    ms = sent_by_id.get(mention.get("sid"))
                    if ms is None or ms.field != "body":
                        continue
                    if int(mention.get("char_start", -1)) < cb and int(mention.get("char_end", -1)) > ca:
                        raw_id = str(mention.get("actor_id") or "")
                        ident = self._canonical_d4_identity(raw_id, alias_map)
                        actor = ev.actors.get(ident) or ev.actors.get(raw_id)
                        if not actor:
                            continue
                        typ = actor.get("type")
                        compatible = ((pclass == "person" and typ == "PERSON")
                                      or (pclass == "thing" and typ in {"ORG", "COLLECTIVE"})
                                      or (pclass == "plural" and typ in {"ORG", "COLLECTIVE"}))
                        if not compatible:
                            continue
                        actor_candidates.setdefault(ident, {
                            "identity": ident, "surface": cm.get("text", mention.get("surface", "")),
                            "actor_type": typ, "mention_sentence_id": mention.get("sid"),
                            "cluster_id": cluster.get("cluster_id"),
                        })
            matched_clusters.append({"cluster_id": cluster.get("cluster_id"),
                                     "pronoun_mentions": pron_match,
                                     "candidate_actors": list(actor_candidates.values())})
            if len(actor_candidates) == 1:
                candidate = next(iter(actor_candidates.values()))
                return candidate, {"decision": "unique_type_compatible_actor_in_fastcoref_cluster",
                                   "cluster_id": cluster.get("cluster_id"),
                                   "candidate_actors": list(actor_candidates.values())}
            if len(actor_candidates) > 1:
                return None, {"decision": "multiple_actor_identities_in_fastcoref_cluster",
                              "cluster_id": cluster.get("cluster_id"),
                              "candidate_actors": list(actor_candidates.values())}
        return None, {"decision": "no_compatible_actor_in_fastcoref_cluster", "matched_clusters": matched_clusters}

    def _actor_at(self, ev: Evidence, sid: str, start: int, end: int) -> Optional[str]:
        best = None
        for m in ev.mentions:
            if m["sid"] == sid and m["char_start"] < end and m["char_end"] > start:
                if best is None or (m["char_end"] - m["char_start"]) > (best["char_end"] - best["char_start"]):
                    best = m
        return best["actor_id"] if best else None

    def _speaker_info(self, ev: Evidence, s: Sent, subj) -> Dict[str, Any]:
        head = subj
        sub_tokens = [t for t in subj.subtree if t.dep_ not in {"relcl", "punct"}]
        a, b = tok_range(sub_tokens or [subj], s.base)
        surface = ev.field_text(s.field)[a:b]
        lemma = head.lemma_.lower()
        info: Dict[str, Any] = {
            "speaker_surface": surface, "speaker_char_start": a, "speaker_char_end": b,
            "speaker_head": head.text, "speaker_lemma": lemma, "speaker_kind": "noun_phrase",
            "descriptor": "", "speaker_eligible": True, "speaker_eligibility_basis": "",
            "speaker_sid": s.sid, "speaker_head_i": head.i, "speaker_head_char": s.base + head.idx,
        }
        appos_ent = [c for c in head.children if c.dep_ == "appos" and c.ent_type_ in {"PERSON", "ORG"}]
        hs, he = tok_range([head], s.base)
        actor = self._actor_at(ev, s.sid, hs, he)
        actor = self._canonical_d4_identity(actor, (ev.stats.get("d4_entity_aliases") or {}).get("mapping", {})) if actor else actor
        if actor is None and appos_ent:
            x0, x1 = tok_range([appos_ent[0]], s.base)
            actor = self._actor_at(ev, s.sid, x0, x1)
            if actor:
                info["descriptor"] = " ".join(t.text for t in head.subtree if t.i < appos_ent[0].i and t.dep_ not in {"punct", "det"})
        if lemma in PRONOUNS_SINGULAR | PRONOUNS_PLURAL or head.pos_ == "PRON":
            info["speaker_kind"] = "pronoun"
            # Until resolved, a pronoun is not a verified source. Counting it as
            # eligible made the fixed-point loop stop before continuation recovery.
            info["speaker_eligible"] = False
            info["pronoun"] = head.lower_ if head.lower_ in PRONOUN_CLASS else lemma
            info["pronoun_lemma"] = lemma
            info["speaker_eligibility_basis"] = "pronoun (resolved or kept as unresolved speaker)"
        elif actor:
            info["speaker_kind"] = "actor"
            info["speaker_actor_id"] = actor
            info["speaker_eligibility_basis"] = "named entity or open-vocabulary actor"
            if not info["descriptor"]:
                appos = [c for c in head.children if c.dep_ == "appos"]
                if not actor.startswith("PERSON:"):
                    info["descriptor"] = re.sub(r"^(the|a|an)\s+", "", surface, flags=re.I)
                elif appos:
                    d0, d1 = tok_range(list(appos[0].subtree), s.base)
                    info["descriptor"] = ev.field_text(s.field)[d0:d1]
                else:
                    ent_start = min((t.i for t in head.subtree if t.ent_type_ == "PERSON"), default=head.i)
                    pre = [t for t in head.subtree if t.i < ent_start and t.dep_ not in {"det", "punct", "poss", "case"}]
                    info["descriptor"] = " ".join(t.text for t in pre)
                    aff = [c for c in head.children if c.dep_ == "prep" and c.lower_ in {"of", "from", "at", "with"}
                           and any(g.dep_ == "pobj" for g in c.children)]
                    if aff:
                        d0, d1 = tok_range(list(aff[0].subtree), s.base)
                        aff_txt = ev.field_text(s.field)[d0:d1]
                        info["descriptor"] = (info["descriptor"] + " " + aff_txt).strip() if info["descriptor"] else f"member {aff_txt}"
        else:
            mods = [c.lemma_.lower() for c in head.lefts if c.dep_ in {"compound", "amod", "nmod"} and c.pos_ in {"NOUN", "ADJ", "PROPN"}]
            elig = self.speaker_eligibility(head)
            is_doc = elig["lexical_class"] == "document"
            info["speaker_kind"] = "document" if is_doc else "description"
            info["descriptor"] = " ".join(t.text for t in sub_tokens if t.dep_ not in {"det"}).strip()
            info["speaker_identity"] = ("DOC:" if is_doc else "DESC:") + "_".join(mods + [lemma])
            info["speaker_eligible"] = elig["eligible"]
            info["speaker_eligibility_basis"] = elig["basis"]
            info["speaker_lexical_class"] = elig["lexical_class"]
        return info

    def speaker_eligibility(self, head) -> Dict[str, Any]:
        # WordNet on the head alone loses the source sense of compounds such as
        # "press release" (release is a polysemous noun). Require the full compound.
        compound = " ".join(t.lemma_.lower() for t in sorted(
            [head] + [c for c in head.children if c.dep_ == "compound"], key=lambda t: t.i))
        if compound in {"press release", "news release", "media release", "court order",
                        "court ruling", "news report", "research report", "official statement"}:
            return {"eligible": True, "lexical_class": "document", "basis": "explicit source document compound"}
        if head.ent_type_ in {"PERSON", "ORG", "NORP", "GPE"}:
            return {"eligible": True, "lexical_class": "named_entity", "basis": f"NER {head.ent_type_}"}
        if head.pos_ == "PROPN":
            return {"eligible": True, "lexical_class": "proper_noun", "basis": "proper noun speaker"}
        info = self.typer.classify(head.lemma_.lower())
        if info["any_agent"]:
            return {"eligible": True, "lexical_class": "agent", "basis": f"WordNet agent sense ({info['senses']})"}
        if info["any_document"]:
            return {"eligible": True, "lexical_class": "document", "basis": f"WordNet document sense ({info['senses']})"}
        if not info["in_wordnet"]:
            keep = self.c.get("unknown_noun_speaker_policy", "keep") == "keep"
            return {"eligible": keep, "lexical_class": "unknown", "basis": "not in WordNet; policy=" + ("keep" if keep else "drop")}
        return {"eligible": False, "lexical_class": "other",
                "basis": f"WordNet: no person/group/organisation/document sense ({info['senses']})"}

    # ------------------------------------------------------------------------------
    # D4 attribution extraction (v1.6.0: evidence-first cue registration)
    # ------------------------------------------------------------------------------
    def _attributions(self, ev: Evidence) -> None:
        """Detect attributions and register cues only when attribution evidence exists.

        A candidate speech verb becomes an attribution cue only when it has attributed
        content: an adjacent quotation, a clausal/infinitival complement, a post-posed tag
        or (for stance verbs) a noun-phrase object. A reporting-like verb used as an ordinary
        narrative action ("..., announcing the first-ever monetary policy") has no such
        evidence; it is recorded in stats["d4_unregistered_candidate_verbs"] with the reason
        and is NOT a cue (so it can neither be linked nor counted as unresolved). Once a cue
        is registered, a speaker that cannot be determined remains an unresolved cue.
        """
        cfgq = int(self.c["min_direct_quote_words"])
        used_verbs: set = set()
        by_para: Dict[str, List[Sent]] = {}
        for s in ev.sentences:
            by_para.setdefault(s.pid, []).append(s)
        aid = 0
        cues: Dict[str, Dict[str, Any]] = {}
        ev.stats["attribution_cues"] = cues
        unregistered: List[Dict[str, Any]] = []
        ev.stats["d4_unregistered_candidate_verbs"] = unregistered
        para_by_id = {str(p.get("paragraph_id")): p for p in ev.article.paragraphs}

        def mark(kind: str, field: str, start: int, **extra: Any) -> str:
            key = f"{kind}:{field}:{start}"
            cues.setdefault(key, {"kind": kind, "field": field, "char_start": start, **extra})
            return key

        def reporting_verbs(s: Sent):
            for t in s.span:
                if t.lemma_.lower() in ATTRIBUTION_VERBS and t.pos_ in {"VERB", "AUX"}:
                    pos = s.base + t.idx
                    if any(a <= pos < b for a, b in s.quote_ranges):
                        continue
                    yield t

        def own_subject(v):
            for c in v.children:
                if c.dep_ == "nsubj":
                    return c, "nsubj"
            for c in v.children:
                if c.dep_ == "nsubjpass":
                    return c, "nsubjpass"
            return None, ""

        def speaker_subject(v, allow_inverted: bool = False, depth: int = 0):
            """Return (speaker_token, how, exclusion_reason).

            A passive verb's grammatical subject is the addressee/theme, not the speaker
            ("X was told that ..."); only a by-agent can be the speaker.
            """
            subj, how = own_subject(v)
            if how == "nsubjpass":
                for ag in (c for c in v.children if c.dep_ == "agent"):
                    po = [g for g in ag.children if g.dep_ == "pobj"]
                    if po:
                        return po[0], "passive_agent", ""
                return None, "", "agentless_passive_reporting_no_stated_source"
            if subj is not None:
                if subj.lower_ in RELATIVE_PRONOUNS and v.dep_ == "relcl":
                    return v.head, "relative_clause_head", ""
                return subj, "nsubj", ""
            if depth < 4:
                if v.dep_ in {"conj", "xcomp", "parataxis"}:
                    return speaker_subject(v.head, False, depth + 1)
                if v.dep_ == "advcl" and v.tag_ in {"VBG", "VBN"} and v.head.pos_ in {"VERB", "AUX"}:
                    return speaker_subject(v.head, False, depth + 1)
                if v.dep_ == "pcomp":
                    h = v.head
                    if h.pos_ == "ADP":
                        h = h.head
                    if h.pos_ in {"VERB", "AUX"}:
                        sub2, how2 = own_subject(h)
                        if sub2 is not None:
                            return sub2, "controller_" + how2, ""
                if v.dep_ == "acl" and v.head.pos_ in {"NOUN", "PROPN"}:
                    return v.head, "modified_noun", ""
            if allow_inverted:
                for c in v.children:
                    if c.i > v.i and c.dep_ in {"dobj", "attr", "npadvmod", "nmod", "appos"}:
                        if c.ent_type_ in {"PERSON", "ORG"} or any(t.ent_type_ in {"PERSON", "ORG"} for t in c.subtree) \
                                or self.is_actor_noun(c)[0]:
                            return c, "inverted_subject", ""
            return None, "", ""

        def postverbal_speaker_fallback(v, s):
            """Recover a clearly postverbal named/role source when the parser omitted its subject.

            This fallback is deliberately narrow: it inspects only a short span immediately
            after the reporting verb, prefers a unique PERSON/ORG/NORP/GPE entity, and only
            falls back to a unique source-eligible role noun. It does not scan the whole
            attributed clause or choose the nearest arbitrary noun.
            """
            after_i = v.i + 1
            max_tokens = 7
            end_i = min(s.span.end, after_i + max_tokens)
            ents = [ent for ent in s.span.doc.ents
                    if after_i <= ent.start < end_i and ent.label_ in {"PERSON", "ORG", "NORP", "GPE"}]
            # A candidate source must begin within the small postverbal window.
            if len(ents) == 1:
                return ents[0].root, "postverbal_named_entity_fallback", ""
            if len(ents) > 1:
                return None, "", "multiple_postverbal_named_entity_candidates"
            role_candidates = []
            for tok in s.span.doc[after_i:end_i]:
                if tok.lower_ in {"that", "whether", "if", "what", "how", "when", "where"}:
                    break
                if tok.pos_ == "VERB" and tok.tag_ in {"VBD", "VBP", "VBZ", "MD"}:
                    break
                if tok.pos_ not in {"NOUN", "PROPN"} or tok.dep_ in {"compound", "amod", "det", "poss"}:
                    continue
                named = tok.ent_type_ in {"PERSON", "ORG", "NORP", "GPE"}
                explicit_role = tok.lemma_.lower() in D4_POSTVERBAL_SPEAKER_NOUNS
                if not (named or explicit_role):
                    continue
                eligibility = self.speaker_eligibility(tok)
                if named or eligibility.get("eligible"):
                    role_candidates.append(tok)
            # Multiple eligible nouns are ambiguous, not resolved by proximity alone.
            unique = {t.i: t for t in role_candidates}
            if len(unique) == 1:
                return next(iter(unique.values())), "postverbal_role_noun_fallback", ""
            if len(unique) > 1:
                return None, "", "multiple_postverbal_role_candidates"
            return None, "", ""

        def content_evidence(v):
            lem = v.lemma_.lower()
            cc = [c for c in v.children if c.dep_ == "ccomp"]
            if cc:
                return "clausal_complement", cc[0]
            xc = [c for c in v.children if c.dep_ == "xcomp"
                  and any(g.dep_ == "aux" and g.lower_ == "to" for g in c.children)]   # "urged X to ...", not "discussed forming ..."
            if xc and lem not in CLAUSAL_ONLY_VERBS:
                return "infinitival_complement", xc[0]
            if lem in STANCE_OBJECT_VERBS:
                do = [c for c in v.children if c.dep_ == "dobj"]
                if do:
                    return "stance_object", do[0]
            if v.dep_ == "parataxis" and lem not in CLAUSAL_ONLY_VERBS:
                return "postposed_tag", None
            if v.dep_ == "ROOT" and lem in CORE_SPEECH_VERBS:
                # "Jute bags must be available, the adviser announced ...": a finite clause fronted before
                # the speaker's own subject and separated from it by a comma.
                subj_i = [c.i for c in v.children if c.dep_ in SUBJECT_DEPS]
                if subj_i:
                    first = min(subj_i)
                    for c in v.children:
                        if c.dep_ in {"advcl", "ccomp", "parataxis"} and c.right_edge.i < first \
                                and any(g.dep_ in SUBJECT_DEPS for g in c.children) \
                                and any(t.text == "," for t in v.doc[c.right_edge.i + 1: first]):
                            return "fronted_content_clause", c
            return None, None

        def speaker_key(cs: Sent, subj) -> str:
            if subj.pos_ == "PRON":
                return "PRON:" + subj.lower_
            hs, he = tok_range([subj], cs.base)
            return self._actor_at(ev, cs.sid, hs, he) or "TOK:" + subj.lemma_.lower()

        def quote_has_clause(q: Dict[str, Any], sents: List[Sent]) -> bool:
            for cs in sents:
                for t in cs.span:
                    p = cs.base + t.idx
                    if q["char_start"] <= p < q["char_end"] and (
                            t.tag_ in {"VBD", "VBZ", "VBP", "MD"} or (t.dep_ == "ROOT" and t.pos_ in {"VERB", "AUX"})):
                        return True
            return False

        def quote_only_paragraph(pid: str) -> bool:
            para = para_by_id.get(pid)
            if not para:
                return False
            text = str(para.get("text", ""))
            base = int(para.get("char_start", 0))
            spans = sorted((q["char_start"] - base, q["char_end"] - base) for q in ev.quotes
                           if q["paragraph_id"] == pid and q.get("field") == "body")
            if not spans:
                return False
            residual, last = [], 0
            for a, b in spans:
                residual.append(text[last:max(a, last)])
                last = max(last, b)
            residual.append(text[last:])
            return re.search(r"[^\W\d_]", " ".join(residual)) is None

        for pid, sents in by_para.items():
            quotes = [q for q in ev.quotes if q["paragraph_id"] == pid]
            for q in quotes:
                cue = mark("quote", q["field"], q["char_start"], char_end=q["char_end"], paragraph_id=pid)
                overlapping_sents = [s for s in sents if s.start < q["char_end"] and s.end > q["char_start"]]
                max_distance = int(self.c.get("quote_speaker_max_char_distance", 180))
                sentence_window = int(self.c.get("quote_speaker_sentence_window", 2))
                if overlapping_sents:
                    first_order = min(x.order for x in overlapping_sents)
                    last_order = max(x.order for x in overlapping_sents)
                    cand_sents = [cs for cs in sents
                                  if first_order - sentence_window <= cs.order <= last_order + sentence_window
                                  and (cs.start < q["char_end"] and cs.end > q["char_start"]
                                       or min(abs(cs.end - q["char_start"]), abs(cs.start - q["char_end"])) <= max_distance)]
                else:
                    cand_sents = [cs for cs in sents
                                  if min(abs(cs.end - q["char_start"]), abs(cs.start - q["char_end"])) <= max_distance]
                candidate_hits = []
                for candidate_sent in cand_sents:
                    for v in reporting_verbs(candidate_sent):
                        if v.lemma_.lower() in CLAUSAL_ONLY_VERBS and content_evidence(v)[0] is None:
                            continue        # "were continuing in a 'regular ...' manner" is not a speech act
                        subj, how, why = speaker_subject(v, allow_inverted=True)
                        if subj is None:
                            continue
                        vpos = candidate_sent.base + v.idx
                        distance = (0 if q["char_start"] <= vpos <= q["char_end"]
                                    else min(abs(vpos - q["char_end"]), abs(vpos - q["char_start"])))
                        candidate_hits.append((distance, candidate_sent, v, subj, how))
                candidate_hits.sort(key=lambda item: (item[0], item[1].order, item[2].i))
                cues[cue]["speaker_candidate_audit"] = [
                    {"distance_chars": int(item[0]), "sentence_id": item[1].sid,
                     "verb": item[2].text, "speaker_surface": item[3].text,
                     "speaker_identity_candidate": speaker_key(item[1], item[3]),
                     "speaker_subject_how": item[4]}
                    for item in candidate_hits
                ]
                best, best_d, best_how = None, None, ""
                candidate_hits = [item for item in candidate_hits if item[0] <= max_distance]
                unresolved_detail = "no_speech_cue_in_bounded_same_paragraph_window"
                if len(candidate_hits) == 1:
                    best_d, best_sent, best_verb, best_subj, best_how = candidate_hits[0]
                    best = (best_sent, best_verb, best_subj)
                elif candidate_hits:
                    keys = {speaker_key(h[1], h[3]) for h in candidate_hits}
                    first_hit, second_hit = candidate_hits[0], candidate_hits[1]
                    if len(keys) == 1:
                        # Several cues, all naming the same speaker ("..., he said, adding ...").
                        best_d, best_sent, best_verb, best_subj, best_how = first_hit
                        best = (best_sent, best_verb, best_subj)
                    elif first_hit[0] <= 60 and second_hit[0] - first_hit[0] >= 30:
                        best_d, best_sent, best_verb, best_subj, best_how = first_hit
                        best = (best_sent, best_verb, best_subj)
                    else:
                        unresolved_detail = "competing_speaker_cues_for_different_speakers"
                if q["unclosed"]:
                    cues[cue]["unresolved_reason"] = "unclosed_quotation"
                near = best is not None and best_d is not None and best_d <= 60
                if not q["unclosed"] and not near:
                    if q["words"] < cfgq:
                        cues[cue]["exclusion_reason"] = "short_quoted_phrase_without_speaker_cue"
                        continue
                    if (self.c.get("quoted_phrase_requires_clause_or_adjacent_cue", True)
                            and not quote_has_clause(q, overlapping_sents)):
                        cues[cue]["exclusion_reason"] = "quoted_name_title_or_phrase_without_clause_or_speaker_cue"
                        continue
                aid += 1
                rec: Dict[str, Any] = {
                    "attribution_id": f"{ev.side}-ATT{aid}", "type": "direct",
                    "content_char_start": q["char_start"], "content_char_end": q["char_end"],
                    "content": q["text"].strip('"'), "field": q["field"], "paragraph_id": pid,
                    "cue_ids": [cue],
                    "continuation_of_char_start": q.get("continuation_of_char_start"),
                }
                if best and best_d is not None:
                    s, v, subj = best
                    used_verbs.add((s.sid, v.i))
                    rec["cue_ids"].append(mark("reporting", s.field, s.base + v.idx, sentence_id=s.sid))
                    rec.update({
                        "sid": s.sid, "verb": v.text, "verb_lemma": v.lemma_.lower(),
                        "resolution": "same_or_adjacent_sentence", "speaker_subject_how": best_how,
                        **self._speaker_info(ev, s, subj),
                    })
                else:
                    unresolved_rec = {
                        "sid": cand_sents[0].sid if cand_sents else sents[0].sid, "verb": "", "verb_lemma": "",
                        "resolution": "unresolved", "speaker_kind": "unidentified",
                        "speaker_identity": "UNIDENTIFIED", "speaker_surface": "",
                        "descriptor": "unidentified speaker", "speaker_eligible": False,
                        "speaker_eligibility_basis": "unidentified speaker cannot serve as a cited source",
                        "unresolved_reason": unresolved_detail,
                    }
                    if q.get("continuation_of_char_start") is not None:
                        previous_start = int(q["continuation_of_char_start"])
                        previous = next((a for a in reversed(ev.attributions)
                                         if a.get("type") == "direct" and a.get("field") == q["field"]
                                         and int(a.get("content_char_start", -1)) == previous_start), None)
                        if previous and previous.get("speaker_eligible") is True and previous.get("speaker_identity") \
                                and previous.get("speaker_identity") != "UNIDENTIFIED" \
                                and not str(previous.get("speaker_identity")).startswith("UNRESOLVED_PRONOUN"):
                            rec.update({k: previous[k] for k in INHERITED_SPEAKER_KEYS if k in previous})
                            rec.update({"sid": previous.get("sid"), "verb": previous.get("verb", ""),
                                        "verb_lemma": previous.get("verb_lemma", ""),
                                        "resolution": "explicit_multparagraph_quote_continuation"})
                        else:
                            unresolved_rec["unresolved_reason"] = "continuing_quotation_without_resolved_initial_speaker"
                            rec.update(unresolved_rec)
                    else:
                        if (self.c.get("untagged_quote_paragraph_continuation", True)
                                and q["field"] == "body" and quote_only_paragraph(pid)):
                            rec["pending_untagged_paragraph"] = True
                            unresolved_rec["unresolved_reason"] = "untagged_quote_paragraph_without_unambiguous_previous_speaker"
                        rec.update(unresolved_rec)
                ev.attributions.append(rec)

            for s in sents:
                for v in reporting_verbs(s):
                    if (s.sid, v.i) in used_verbs:
                        continue
                    evidence_kind, comp_tok = content_evidence(v)
                    if evidence_kind is None:
                        unregistered.append({
                            "sentence_id": s.sid, "verb": v.text, "char_start": s.base + v.idx,
                            "reason": "no_attributed_content_evidence_ordinary_narrative_use",
                        })
                        continue
                    subj, how, why = speaker_subject(v, allow_inverted=False)
                    if subj is None and not why:
                        subj, how, why = postverbal_speaker_fallback(v, s)
                    cue = mark("reporting", s.field, s.base + v.idx, sentence_id=s.sid, evidence=evidence_kind)
                    if why:
                        cues[cue]["exclusion_reason"] = why
                        continue
                    if evidence_kind == "postposed_tag" and subj is not None:
                        excl_ids = {x.i for x in v.subtree}
                        excl_ids.add(subj.i)
                        main_toks = [
                            t for t in v.head.subtree
                            if t.i not in excl_ids and t.dep_ != "punct" and s.span.start <= t.i < s.span.end
                        ]
                        if main_toks:
                            c0, c1 = tok_range(main_toks, s.base)
                            if not any(a < c1 and b > c0 for a, b in s.quote_ranges):
                                aid += 1
                                used_verbs.add((s.sid, v.i))
                                ev.attributions.append({
                                    "attribution_id": f"{ev.side}-ATT{aid}", "type": "indirect", "sid": s.sid,
                                    "verb": v.text, "verb_lemma": v.lemma_.lower(),
                                    "content_char_start": c0, "content_char_end": c1,
                                    "content": ev.field_text(s.field)[c0:c1], "field": s.field,
                                    "paragraph_id": s.pid, "resolution": "parataxis_head",
                                    "cue_ids": [cue], "speaker_subject_how": how,
                                    **self._speaker_info(ev, s, subj),
                                })
                                continue
                    if subj is None:
                        cues[cue]["unresolved_reason"] = "reporting_predicate_missing_syntactic_speaker"
                        continue
                    if comp_tok is None:
                        cues[cue]["exclusion_reason"] = "reporting_predicate_without_separable_attributed_content"
                        continue
                    if v.lemma_.lower() in SHOW_VERBS and subj.pos_ != "PRON" \
                            and not self.speaker_eligibility(subj)["eligible"]:
                        cues[cue]["exclusion_reason"] = "reporting_like_verb_with_non_source_subject"
                        continue
                    c0, c1 = tok_range(list(comp_tok.subtree), s.base)
                    if any(a < c1 and b > c0 for a, b in s.quote_ranges):
                        linked_to_quote = False
                        for att in ev.attributions:
                            if (att["type"] == "direct" and att["field"] == s.field
                                    and att["content_char_start"] < c1 and att["content_char_end"] > c0):
                                att["cue_ids"].append(cue)
                                linked_to_quote = True
                        if linked_to_quote:
                            continue
                        # A scare-quoted word inside a paraphrase ("... was \"normal\"") created no quote record,
                        # so the paraphrase itself must be registered rather than leaving the cue unlinked.
                    aid += 1
                    used_verbs.add((s.sid, v.i))
                    ev.attributions.append({
                        "attribution_id": f"{ev.side}-ATT{aid}", "type": "indirect", "sid": s.sid,
                        "verb": v.text, "verb_lemma": v.lemma_.lower(),
                        "content_char_start": c0, "content_char_end": c1,
                        "content": ev.field_text(s.field)[c0:c1], "field": s.field,
                        "paragraph_id": s.pid, "resolution": "dependency",
                        "cue_ids": [cue], "speaker_subject_how": how,
                        **self._speaker_info(ev, s, subj),
                    })
                for t in s.span:
                    if (t.lower_ == "according" and t.i + 1 < s.span.end and t.doc[t.i + 1].lower_ == "to"
                            and not any(a <= s.base + t.idx < b for a, b in s.quote_ranges)):
                        cue = mark("according_to", s.field, s.base + t.idx, sentence_id=s.sid)
                        to = t.doc[t.i + 1]
                        pobj = [c for c in to.children if c.dep_ == "pobj"] or [c for c in t.children if c.dep_ == "pobj"]
                        if not pobj:
                            cues[cue]["exclusion_reason"] = "according_to_without_explicit_source_object"
                            continue
                        if pobj[0].lemma_.lower() in {"protocol", "procedure", "instructions", "instruction"}:
                            cues[cue]["exclusion_reason"] = "procedural_compliance_not_a_reported_perspective"
                            continue
                        pp0, pp1 = tok_range([t] + list(pobj[0].subtree), s.base)
                        left = (s.start, pp0)
                        right = (pp1, s.end)
                        c0, c1 = max([left, right], key=lambda r: r[1] - r[0])
                        txt = ev.field_text(s.field)[c0:c1].strip(" ,.")
                        if word_count(txt) < 3:
                            continue
                        off = ev.field_text(s.field)[c0:c1].find(txt)
                        c0 = c0 + max(off, 0)
                        c1 = c0 + len(txt)
                        aid += 1
                        ev.attributions.append({
                            "attribution_id": f"{ev.side}-ATT{aid}", "type": "according_to", "sid": s.sid,
                            "verb": "according to", "verb_lemma": "according_to",
                            "content_char_start": c0, "content_char_end": c1, "content": txt,
                            "field": s.field, "paragraph_id": s.pid, "resolution": "dependency",
                            "cue_ids": [cue],
                            **self._speaker_info(ev, s, pobj[0]),
                        })
        for a in ev.attributions:   # a speaker carried only as an actor id must be visible to chain linking
            if not a.get("speaker_identity") and a.get("speaker_actor_id"):
                a["speaker_identity"] = a["speaker_actor_id"]
        def resolved_count():
            return sum(1 for x in ev.attributions if x.get("speaker_eligible") is True
                       and x.get("speaker_identity") and x.get("speaker_kind") not in {"pronoun", "unidentified"})
        for _ in range(len(ev.attributions) + 1):
            before = resolved_count()
            self._resolve_pronoun_speakers(ev)
            self._link_quote_continuations(ev)
            if resolved_count() == before:
                break
        for a in ev.attributions:
            if not a.get("speaker_identity"):
                a["speaker_identity"] = a.get("speaker_actor_id") or "UNIDENTIFIED"
            if a["speaker_identity"] == "UNIDENTIFIED":
                a["speaker_eligible"] = False
                a["speaker_eligibility_basis"] = "unidentified speaker"
                a.setdefault("unresolved_reason", "speaker_not_identified")
            elif a["speaker_identity"] == "UNRESOLVED_PRONOUN" or (
                a.get("speaker_kind") == "pronoun" and not a.get("speaker_actor_id")
            ):
                a["speaker_identity"] = f"UNRESOLVED_PRONOUN:{a.get('pronoun', '')}"
                a["speaker_eligible"] = False
                a["speaker_eligibility_basis"] = "unresolved pronoun cannot be matched as a verified source"

    # ------------------------------------------------------------------------------
    # Pronoun resolution: unique, contextually supported, type-compatible antecedent
    # ------------------------------------------------------------------------------
    def _candidate_semantics(self, tok, identity: str = "") -> Tuple[str, str]:
        """(semantic class, number) of a candidate antecedent head token."""
        et = tok.ent_type_
        if identity.startswith("PERSON:"):
            return "person", "sg"
        if et == "PERSON":
            return "person", "sg"
        if et in {"ORG", "GPE"}:
            return "org", "sg"
        if et == "NORP":
            return "group", "pl"
        number = "pl" if tok.tag_ in {"NNS", "NNPS"} else "sg"
        return self.typer.semantic_class(tok.lemma_.lower()), number

    @staticmethod
    def _pronoun_compatible(pclass: str, sem: str, number: str) -> bool:
        if pclass == "person":      # he / she / him / her: one individual person
            return sem == "person" and number == "sg"
        if pclass == "thing":       # it: one organisation, institution, group or document
            return sem in {"org", "group", "document"} and number == "sg"
        if pclass == "plural":      # they / them: plural persons or groups, or a collective organisation
            return (sem == "person" and number == "pl") or sem in {"org", "group"}
        return False

    def _antecedent_candidates(self, ev: Evidence, a: Dict[str, Any], pclass: str, window: int
                               ) -> List[Dict[str, Any]]:
        sb = ev.sent_by_id()
        s0 = sb[a["sid"]]
        pron_char = int(a.get("speaker_head_char", a.get("speaker_char_start", s0.start)))
        entities: Dict[str, Dict[str, Any]] = {}
        # A bare acronym noun ("IMF") is the same entity as the unique organisation it abbreviates.
        acr_ids: Dict[str, set] = {}
        for aid_, act in ev.actors.items():
            if act.get("type") == "ORG" and act.get("acronym") and len(act["acronym"]) >= 2:
                acr_ids.setdefault(act["acronym"], set()).add(aid_)
        acronym_alias = {f"COLLECTIVE:{k}": next(iter(v)) for k, v in acr_ids.items() if len(v) == 1}

        # A role noun ("the minister") is the same entity as the one person the article introduced with
        # that role ("Finance Minister X"), but only when exactly one named person carries that role.
        role_holders: Dict[str, set] = {}
        for m in ev.mentions:
            ident_m = m.get("actor_id") or m.get("identity") or ""
            if not str(ident_m).startswith("PERSON:"):
                continue
            ms = sb.get(m["sid"])
            if ms is None:
                continue
            htok = ms.span.doc[int(m["head_i"])]
            for c in htok.children:
                if c.dep_ in {"compound", "appos", "amod", "nmod"} and c.ent_type_ == "" and c.pos_ == "NOUN" \
                        and self.typer.semantic_class(c.lemma_.lower()) == "person":
                    role_holders.setdefault(c.lemma_.lower(), set()).add(ident_m)
        role_alias: Dict[str, str] = {}
        for ident_c in {m.get("actor_id") or m.get("identity") for m in ev.mentions}:
            if str(ident_c).startswith("COLLECTIVE:"):
                holders = role_holders.get(str(ident_c).split(":", 1)[1].split("_")[-1], set())
                if len(holders) == 1:
                    role_alias[ident_c] = next(iter(holders))

        def add(identity: str, info: Dict[str, Any], surface: str, cs: Sent, sem: str, number: str,
                supported: bool, origin: str) -> None:
            identity = role_alias.get(identity, identity)
            identity = self._canonical_d4_identity(identity, (ev.stats.get("d4_entity_aliases") or {}).get("mapping", {}))
            if identity.startswith("PERSON:"):
                sem, number = "person", "sg"
            if not self._pronoun_compatible(pclass, sem, number):
                return
            ent = entities.setdefault(identity, {
                "identity": identity, "info": info, "surface": surface, "sid": cs.sid, "order": cs.order,
                "sem": sem, "number": number, "supported": False, "origin": set(),
                "support_score": 0.0, "support_features": set(),
            })
            ent["origin"].add(origin)
            ent["supported"] = ent["supported"] or supported
            distance = max(0, int(s0.order - cs.order))
            # Strong evidence: a previously resolved source. Moderate evidence: a
            # grammatical subject. Same-paragraph/immediate-sentence context is only a
            # modest boost, so proximity cannot independently resolve an ambiguous pronoun.
            base_score = 4.0 if origin == "prior_speaker" else (2.0 if supported else 0.0)
            features = {origin}
            if cs.pid == s0.pid:
                base_score += 1.0
                features.add("same_paragraph")
            if distance == 1:
                base_score += 0.5
                features.add("immediately_preceding_sentence")
            elif distance == 2:
                base_score += 0.25
                features.add("two_sentence_distance")
            if base_score > float(ent.get("support_score", 0.0)):
                ent["support_score"] = base_score
                ent["support_features"] = set(features)
                ent["info"], ent["surface"], ent["sem"], ent["number"] = info, surface, sem, number
            if cs.order > ent["order"]:
                ent["order"], ent["sid"] = cs.order, cs.sid
            ent["sentence_distance"] = min(distance, int(ent.get("sentence_distance", distance)))

        # (1) Entities that already spoke in the window (prior attributions with a resolved speaker,
        #     including pronoun and continuation speakers): positioned at the attribution itself.
        for b in ev.attributions:
            ident = str(b.get("speaker_identity") or "")
            if b is a or not b.get("speaker_eligible") or not ident or ident == "UNIDENTIFIED" \
                    or ident.startswith("UNRESOLVED_PRONOUN") or b.get("speaker_kind") == "pronoun":
                continue
            cs = sb.get(b.get("sid"))
            if cs is None or not (s0.order - window <= cs.order <= s0.order):
                continue
            if cs.order == s0.order and int(b.get("speaker_head_char", 0)) >= pron_char:
                continue
            if b.get("antecedent"):
                sem, number = b["antecedent"]["sem"], b["antecedent"]["number"]
                surface = b["antecedent"].get("surface", "")
            else:
                hs = sb.get(b.get("speaker_sid"))
                if hs is None or b.get("speaker_head_i") is None:
                    continue
                sem, number = self._candidate_semantics(hs.span.doc[int(b["speaker_head_i"])], ident)
                surface = b.get("speaker_surface", "")
            identity = acronym_alias.get(ident, ident)
            add(identity, {k: b[k] for k in INHERITED_SPEAKER_KEYS if k in b}, surface, cs, sem, number,
                True, "prior_speaker")
        # (2) Entities mentioned in the window that are the grammatical subject of a clause.
        for m in ev.mentions:
            cs = sb.get(m["sid"])
            if cs is None or not (s0.order - window <= cs.order <= s0.order):
                continue
            tok = cs.span.doc[int(m["head_i"])]
            tchar = cs.base + tok.idx
            if tok.ent_type_ == "" and tok.dep_ in {"compound", "appos", "nmod", "amod"} \
                    and tok.head.ent_type_ in {"PERSON", "ORG"}:
                continue            # a role/title inside a named entity's own noun phrase, not a second entity
            if tok.ent_type_ == "" and any(c.dep_ in {"appos", "compound", "conj"} and c.ent_type_ in {"PERSON", "ORG"}
                                           for c in tok.children):
                continue            # "State Minister ..., Zunaid Ahmed Palak": the role noun and the name are one entity
            if tok.ent_type_ == "" and tok.dep_ == "compound" and tok.head.pos_ in {"NOUN", "PROPN"} \
                    and self.typer.semantic_class(tok.head.lemma_.lower()) != "person":
                continue            # a modifier such as "visitor" in "daily visitor limit" is not an actor
            if cs.order == s0.order and tchar >= pron_char:
                continue            # only antecedents that precede the pronoun
            if cs.order == s0.order and not (tok.dep_ in SUBJECT_DEPS or (
                    tok.dep_ in {"appos", "compound", "conj"} and tok.head.dep_ in SUBJECT_DEPS)):
                continue            # inside the pronoun's own sentence only the subject can be its antecedent
            if any(qa <= tchar < qb for qa, qb in cs.quote_ranges):
                continue            # a name inside quoted speech is not the narrator's antecedent
            info = self._speaker_info(ev, cs, tok)
            if info.get("speaker_kind") == "pronoun" or not info.get("speaker_eligible"):
                continue
            if tok.ent_type_ == "" and tok.tag_ in {"NN"} and not any(
                    c.dep_ in {"det", "poss", "amod", "nummod", "compound"} for c in tok.children) \
                    and tok.dep_ not in {"appos", "compound"}:
                continue            # a bare singular common noun ("paddy", "visitor") is a mass or generic use, not a specific actor
            identity = info.get("speaker_actor_id") or info.get("speaker_identity")
            if not identity:
                continue
            identity = acronym_alias.get(identity, identity)
            sem, number = self._candidate_semantics(tok, identity)
            subject_like = tok.dep_ in SUBJECT_DEPS or (
                tok.dep_ in {"appos", "compound", "conj"} and tok.head.dep_ in SUBJECT_DEPS)
            add(identity, info, info.get("speaker_surface", ""), cs, sem, number, subject_like, "mention")
        return list(entities.values())

    def _resolve_pronoun_speakers(self, ev: Evidence) -> None:
        """Resolve pronoun speakers only to a well-supported, type-compatible antecedent.

        Compatibility is checked first. Previously resolved speakers and grammatical subjects
        receive stronger evidence than paragraph proximity. If more than one candidate remains,
        the best candidate must exceed the configured evidence margin; recency alone cannot
        resolve ambiguity. Unresolved pronouns remain unresolved for D4 accounting.
        """
        window = int(self.c["coref_window_sentences"])
        order = {s.sid: s.order for s in ev.sentences}
        for a in sorted(ev.attributions, key=lambda x: (order.get(x.get("sid"), 0), x.get("content_char_start", 0))):
            if a.get("speaker_kind") != "pronoun":
                continue            # not a pronoun speaker, or already resolved in an earlier pass
            pclass = PRONOUN_CLASS.get(str(a.get("pronoun", "")).lower())
            if pclass is None:
                a["pronoun_resolution"] = "unresolved (pronoun class not resolvable)"
                a["unresolved_reason"] = "pronoun_not_resolvable"
                continue
            fc_candidate, fc_audit = self._fastcoref_speaker_antecedent(ev, a, pclass)
            a["fastcoref_resolution_audit"] = fc_audit
            if fc_candidate is not None:
                ident = fc_candidate["identity"]
                actor = ev.actors.get(ident, {})
                a.update({
                    "speaker_kind": "actor", "speaker_actor_id": ident, "speaker_identity": ident,
                    "speaker_eligible": True,
                    "speaker_eligibility_basis": "FastCoref cluster containing one type-compatible article actor",
                    "descriptor": ev.descriptors.get(ident, ""),
                    "pronoun_resolution": "fastcoref_unique_entity_cluster",
                    "antecedent": {"identity": ident, "surface": fc_candidate.get("surface", ""),
                                   "sem": "person" if actor.get("type") == "PERSON" else "org",
                                   "number": "sg" if actor.get("type") == "PERSON" else "pl"},
                })
                a.pop("unresolved_reason", None)
                continue
            all_cands = self._antecedent_candidates(ev, a, pclass, window)
            a["pronoun_candidates"] = [{"identity": c["identity"], "surface": c["surface"], "sentence_id": c["sid"],
                                        "supported": c["supported"],
                                        "support_score": round(float(c.get("support_score", 0.0)), 3),
                                        "support_features": sorted(c.get("support_features", [])),
                                        "sentence_distance": c.get("sentence_distance")}
                                       for c in all_cands]
            # Only previously resolved sources or grammatical subjects are supported.
            # Multiple candidates are resolved only when one has a clear evidence margin;
            # recency by itself is deliberately insufficient.
            c, resolution_audit = select_supported_antecedent(
                all_cands, float(self.c.get("pronoun_resolution_margin", 1.5))
            )
            a["pronoun_resolution_audit"] = resolution_audit
            if c is None:
                reason = resolution_audit.get("decision", "no_supported_candidate")
                a["pronoun_resolution"] = f"unresolved ({reason})"
                a["unresolved_reason"] = ("pronoun_ambiguous_antecedent" if all_cands
                                          else "pronoun_no_compatible_antecedent")
                continue
            info = c["info"]
            a.update({
                "speaker_kind": info["speaker_kind"], "speaker_identity": c["identity"],
                "speaker_eligible": info["speaker_eligible"],
                "speaker_eligibility_basis": info["speaker_eligibility_basis"],
                "descriptor": info.get("descriptor", "") or ev.descriptors.get(c["identity"], ""),
                "pronoun_resolution": "unique_best_supported_antecedent",
                "antecedent": {"identity": c["identity"], "surface": c["surface"], "sentence_id": c["sid"],
                               "sem": c["sem"], "number": c["number"]},
            })
            if info.get("speaker_actor_id"):
                a["speaker_actor_id"] = info["speaker_actor_id"]
            else:
                a.pop("speaker_actor_id", None)
            if info.get("speaker_lexical_class"):
                a["speaker_lexical_class"] = info["speaker_lexical_class"]
            a.pop("unresolved_reason", None)

    def _link_quote_continuations(self, ev: Evidence) -> None:
        """Link quotation segments that have no speech cue of their own.

        (a) forward: a segment that is explicitly continued in the next paragraph (the
            paragraph opens with a quote mark after an unmatched quote) takes the speaker of
            the tagged continuation. This is the standard layout of a multi-paragraph quotation.
        (b) backward: a paragraph that consists only of quotation and has no tag takes the
            single resolved speaker of the immediately preceding paragraph; it is not applied
            when the preceding paragraph has no attribution, an unresolved one, or two speakers.
        Every inherited link carries its basis in "resolution" for audit.
        """
        cues = ev.stats.get("attribution_cues", {})

        def resolved(a: Dict[str, Any]) -> bool:
            ident = str(a.get("speaker_identity") or "")
            return bool(a.get("speaker_eligible") is True and ident and ident != "UNIDENTIFIED"
                        and not ident.startswith("UNRESOLVED_PRONOUN"))

        def inherit(a: Dict[str, Any], src: Dict[str, Any], basis: str) -> None:
            a.update({k: src[k] for k in INHERITED_SPEAKER_KEYS if k in src})
            if src.get("antecedent"):
                a["antecedent"] = src["antecedent"]
            a.update({"resolution": basis, "inferred_from": src.get("attribution_id"),
                      "verb": src.get("verb", ""), "verb_lemma": src.get("verb_lemma", "")})
            a.pop("unresolved_reason", None)
            a.pop("pending_untagged_paragraph", None)
            for cid in a.get("cue_ids", []):
                if cid in cues and cues[cid].get("unresolved_reason") == "unclosed_quotation":
                    cues[cid].pop("unresolved_reason", None)

        direct = [a for a in ev.attributions if a.get("type") == "direct"]
        for a in sorted(direct, key=lambda x: -int(x["content_char_start"])):
            if resolved(a):
                continue
            nxt = next((b for b in direct if b is not a and b.get("field") == a.get("field")
                        and b.get("continuation_of_char_start") == a["content_char_start"] and resolved(b)), None)
            if nxt is not None:
                inherit(a, nxt, "forward_multiparagraph_quote_continuation")
        if not self.c.get("untagged_quote_paragraph_continuation", True):
            return
        pids = [str(p.get("paragraph_id")) for p in ev.article.paragraphs]
        pos = {p: i for i, p in enumerate(pids)}
        for a in sorted(direct, key=lambda x: int(x["content_char_start"])):
            if resolved(a) or not a.get("pending_untagged_paragraph"):
                continue
            i = pos.get(str(a.get("paragraph_id")), -1)
            if i <= 0:
                continue
            prev = [b for b in ev.attributions if b is not a and str(b.get("paragraph_id")) == pids[i - 1]]
            if not prev or not all(resolved(b) for b in prev):
                continue
            if len({b["speaker_identity"] for b in prev}) != 1:
                continue
            inherit(a, max(prev, key=lambda b: int(b["content_char_start"])), "untagged_quote_paragraph_continuation")

    @staticmethod
    def provenance(ev: Evidence, s: Sent, start: int, end: int) -> Dict[str, Any]:
        for a, b in s.quote_ranges:
            if a <= start and end <= b + 1:
                spk = None
                for att in ev.attributions:
                    if att["type"] == "direct" and att["content_char_start"] <= start and end <= att["content_char_end"] and att.get("field") == s.field:
                        spk = att.get("speaker_identity")
                return {"provenance": "direct_quote", "speaker": spk}
        for att in ev.attributions:
            if att.get("sid") != s.sid or att["type"] == "direct":
                continue
            if att["content_char_start"] <= start and end <= att["content_char_end"]:
                return {"provenance": "indirect_quote", "speaker": att.get("speaker_identity")}
        for att in ev.attributions:
            if att.get("sid") == s.sid and att.get("speaker_char_start") is not None:
                if att["speaker_char_start"] <= start and end <= att["speaker_char_end"]:
                    return {"provenance": "speaker", "speaker": att.get("speaker_identity")}
        if any(a < end and b > start for a, b in s.quote_ranges):
            return {"provenance": "unclear", "speaker": None}
        return {"provenance": "narrator", "speaker": None}


# --------------------------------------------------------------------------------------
# Shared embedding helper
# --------------------------------------------------------------------------------------

def cos_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    if a.size == 0 or b.size == 0 or len(a) == 0 or len(b) == 0:
        return np.zeros((len(a), len(b)), dtype=np.float32)
    return np.clip(a @ b.T, -1.0, 1.0)


def max_weight_assignment(sim: np.ndarray, allowed: np.ndarray) -> List[Tuple[int, int, float]]:
    if sim.shape != allowed.shape or sim.ndim != 2:
        raise ValueError("Similarity and eligibility matrices must have the same 2-D shape.")
    if sim.size == 0 or not np.any(allowed):
        return []
    from scipy.optimize import linear_sum_assignment  # type: ignore
    n, m = sim.shape
    if not np.isfinite(sim[allowed]).all():
        raise ValueError("Eligible similarities must be finite.")
    # Each row can opt out at zero. Do not add a per-match cardinality bonus.
    w = np.zeros((n, m + n), dtype=float)
    w[:, :m] = np.where(allowed & (sim > 0), sim, -1.0)
    r, c = linear_sum_assignment(w, maximize=True)
    return [(int(i), int(j), float(sim[i, j])) for i, j in zip(r, c)
            if j < m and allowed[i, j] and sim[i, j] > 0]


def primary_first_issue_assignment(sim: np.ndarray, allowed: np.ndarray, pA: int, pB: int
                                   ) -> Tuple[bool, List[Tuple[int, int, float]]]:
    if not allowed[pA, pB]:
        return False, max_weight_assignment(sim, allowed)
    remaining = allowed.copy()
    remaining[pA, :] = False
    remaining[:, pB] = False
    return True, [(pA, pB, float(sim[pA, pB]))] + max_weight_assignment(sim, remaining)


# --------------------------------------------------------------------------------------
# D1 - Issue Emphasis & Salience
# --------------------------------------------------------------------------------------

CLAUSE_DEPS = {"ROOT", "conj", "advcl", "ccomp", "xcomp", "relcl", "acl", "parataxis"}


def _phrase(tok) -> str:
    mods = [c.lemma_.lower() for c in tok.lefts if c.dep_ in {"compound", "amod"} and c.pos_ in {"NOUN", "PROPN", "ADJ"}]
    return " ".join(mods + [tok.lemma_.lower() if tok.pos_ != "PROPN" else tok.text])


def issue_clauses(ev: Evidence, min_content: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for s in ev.sentences:
        sp = s.span
        heads = [t for t in sp if t.dep_ in CLAUSE_DEPS and t.pos_ in {"VERB", "AUX"}]
        nested = {t.i for t in heads}
        found = False
        for h in heads:
            is_report = h.lemma_.lower() in REPORTING_VERBS
            if is_report and any(c.dep_ in {"ccomp", "xcomp"} for c in h.children):
                continue
            if h.dep_ == "ROOT" and h.lemma_.lower() in {"be"} and not any(c.dep_ in {"attr", "acomp", "nsubj"} for c in h.children):
                continue
            excl = set()
            for c in h.children:
                if c.i in nested and c.dep_ in {"conj", "advcl", "ccomp", "parataxis", "relcl"}:
                    excl.update(x.i for x in c.subtree)
            if is_report:
                excl.add(h.i)
                for c in h.children:
                    if c.dep_ in {"nsubj", "nsubjpass"}:
                        excl.update(x.i for x in c.subtree)
            toks = [t for t in h.subtree if t.i not in excl and t.dep_ != "punct" and t.i >= sp.start and t.i < sp.end]
            content = [t for t in toks if t.pos_ in {"NOUN", "PROPN", "VERB", "ADJ", "NUM"} and not t.is_stop]
            if len(content) < min_content or not any(t.pos_ in {"NOUN", "PROPN"} for t in toks):
                continue
            a, b = tok_range(toks, s.base)
            subj = [c for c in h.children if c.dep_ in {"nsubj", "nsubjpass"}]
            obj = [c for c in h.children if c.dep_ in {"dobj", "attr", "acomp", "oprd"}]
            if not obj:
                for p in h.children:
                    if p.dep_ in {"prep", "agent"}:
                        po = [x for x in p.children if x.dep_ == "pobj"]
                        if po:
                            obj = po
                            break
            if is_report:
                tokset = {t.i for t in toks}
                roots = [c.root for c in sp.noun_chunks if c.root.i in tokset][:3]
                rep = " ".join(_phrase(r) for r in roots) or ev.field_text(s.field)[a:b][:60]
            else:
                rep = " ".join(x for x in [_phrase(subj[0]) if subj else "", h.lemma_.lower(), _phrase(obj[0]) if obj else ""] if x)
            out.append({
                "sid": s.sid, "pid": s.pid, "order": s.order, "is_headline": s.is_headline,
                "is_lead": s.is_lead, "in_opening": s.in_opening, "para_index": s.para_index,
                "char_start": a, "char_end": b, "text": ev.field_text(s.field)[a:b],
                "representation": rep, "field": s.field,
                "context_lemmas": sorted({t.lemma_.lower() for t in toks if t.pos_ in {"NOUN", "PROPN", "VERB", "ADJ"} and not t.is_stop}),
                "proper_terms": sorted({t.text.lower() for t in toks if t.pos_ == "PROPN"}),
            })
            found = True
        if not found and (s.is_headline or s.n_tokens >= 4):
            content = [t for t in sp if t.pos_ in {"NOUN", "PROPN"} and not t.is_stop]
            if len(content) >= max(2, min_content - 1):
                chunks = [c.root for c in sp.noun_chunks][:3]
                rep = " ".join(_phrase(c) for c in chunks) or s.text[:60]
                out.append({
                    "sid": s.sid, "pid": s.pid, "order": s.order, "is_headline": s.is_headline,
                    "is_lead": s.is_lead, "in_opening": s.in_opening, "para_index": s.para_index,
                    "char_start": s.start, "char_end": s.end, "text": s.text.strip(),
                    "representation": rep, "field": s.field,
                    "context_lemmas": sorted({t.lemma_.lower() for t in sp if t.pos_ in {"NOUN", "PROPN", "VERB", "ADJ"} and not t.is_stop}),
                    "proper_terms": sorted({t.text.lower() for t in sp if t.pos_ == "PROPN"}),
                })
    return out


def cluster_issues(clauses: List[Dict[str, Any]], emb: np.ndarray, thr: float) -> List[Dict[str, Any]]:
    clusters: List[Dict[str, Any]] = []
    for i, c in enumerate(clauses):
        best, best_s = None, -1.0
        for k, cl in enumerate(clusters):
            cen = cl["_sum"] / (np.linalg.norm(cl["_sum"]) or 1.0)
            sc = float(np.dot(emb[i], cen))
            if sc > best_s:
                best, best_s = k, sc
        if best is not None and best_s >= thr:
            clusters[best]["members"].append(i)
            clusters[best]["_sum"] = clusters[best]["_sum"] + emb[i]
        else:
            clusters.append({"members": [i], "_sum": emb[i].copy()})
    out = []
    for k, cl in enumerate(clusters):
        idxs = cl["members"]
        mem = [clauses[i] for i in idxs]
        cen = cl["_sum"] / (np.linalg.norm(cl["_sum"]) or 1.0)
        # Pick medoid representation closest to cluster centroid
        best_idx = max(idxs, key=lambda idx: float(np.dot(emb[idx], cen)))
        rep = clauses[best_idx]["representation"]
        lemmas = set().union(*[set(m.get("context_lemmas", [])) for m in mem])
        proper = set().union(*[set(m.get("proper_terms", [])) for m in mem])
        out.append({
            "issue_index": k, "members": mem, "centroid": cen,
            "representation": rep,
            "context_lemmas": sorted(lemmas), "proper_terms": sorted(proper),
            "n_sentences": len({m["sid"] for m in mem}),
            "n_paragraphs": len({m["pid"] for m in mem if m["field"] == "body"}),
            "longest_body_issue_span_words": max((word_count(m["text"]) for m in mem if m["field"] == "body"), default=0),
            "in_headline": any(m["is_headline"] for m in mem),
            "in_lead": any(m["is_lead"] for m in mem),
            "opening_spans": len({m["sid"] for m in mem if m["in_opening"]}),
            "first_order": min(m["order"] for m in mem),
        })
    return out


def issues_contextually_compatible(a: Dict[str, Any], b: Dict[str, Any], c: Dict[str, Any]) -> bool:
    """Plan Section 5.2 step 5: embedding similarity alone does not establish that two
    issue clusters refer to the same event-related issue. Require shared event context:
    a shared named entity, at least the configured number of shared content lemmas, or
    strong containment of the smaller cluster's lemmas."""
    if not bool(c.get("require_contextual_issue_match", True)):
        return True
    la, lb = set(a.get("context_lemmas", [])), set(b.get("context_lemmas", []))
    if not la or not lb:
        # No lexical context could be extracted, so context cannot be verified.
        return False
    if set(a.get("proper_terms", [])) & set(b.get("proper_terms", [])):
        return True
    shared = la & lb
    if len(shared) >= int(c.get("context_min_shared_lemmas", 2)):
        return True
    return (len(shared) / min(len(la), len(lb))) >= float(c.get("context_min_lemma_overlap", 0.5))


def classify_issue_prominence(issues: List[Dict[str, Any]], c: Dict[str, Any]) -> Tuple[Optional[int], bool]:
    if not issues:
        return None, False

    def framing(x):
        return (2 if x["in_headline"] else 0) + (1 if x["in_lead"] else 0)

    ranked = sorted(issues, key=lambda x: (-framing(x), -x["opening_spans"], x["first_order"]))
    tie = len(ranked) > 1 and framing(ranked[0]) == framing(ranked[1]) and ranked[0]["opening_spans"] == ranked[1]["opening_spans"]
    primary = ranked[0]["issue_index"]
    for x in issues:
        if x["issue_index"] == primary:
            x["prominence"] = "primary"
        elif (x["n_sentences"] >= int(c["substantive_min_sentences"])
              or x["n_paragraphs"] >= int(c["substantive_min_paragraphs"])
              or x.get("longest_body_issue_span_words", 0) >= int(c["developed_clause_min_words"])):
            x["prominence"] = "substantive"
        else:
            x["prominence"] = "passing"
    return primary, tie


def d1_anchor(primary_match: bool, unmatched_substantive: int, unmatched_passing: int, prominence_shifts: int,
              meaningful_overlap: int, min_overlap: int, multiple_passing_min: int = 2) -> Tuple[int, str]:
    if primary_match:
        if unmatched_substantive > 0 or prominence_shifts > 0:
            return 2, (
                f"primary angle matches; {unmatched_substantive} unmatched substantive issue(s) and "
                f"{prominence_shifts} material prominence shift(s)"
            )
        if unmatched_passing == 0:
            return 0, "primary angles match; secondary issue profiles comparable"
        if unmatched_passing == 1:
            return 1, "primary angles match; exactly one additional passing issue"
        if unmatched_passing >= multiple_passing_min:
            return 2, (
                f"primary angles match; {unmatched_passing} additional passing issues create "
                "a cumulative secondary-profile difference"
            )
        return 1, f"primary angles match; {unmatched_passing} additional passing issue(s)"
    if meaningful_overlap >= min_overlap:
        return 3, f"primary angles differ; {meaningful_overlap} meaningful substantive overlap(s) retained"
    return 4, "primary angles differ with minimal substantive issue overlap"


def score_issue_emphasis(eA: Evidence, eB: Evidence, cfg: Dict[str, Any], registry: ModelRegistry) -> Dict[str, Any]:
    c = cfg["D1"]
    rec: Dict[str, Any] = {
        "dimension": "D1", "scale": "0-4", "status": D1_SCORING_FAILED, "score": None,
        "issue_match_config_version": f"{cfg['config_version']}::D1::thr={c['issue_match_threshold']}",
    }
    try:
        enc = registry.similarity_encoder()
        bs = int(cfg["runtime"]["batch_size"])
        sides = {}
        for ev in (eA, eB):
            cl = issue_clauses(ev, int(c["min_clause_content_tokens"]))
            if not cl:
                raise ModuleFailure(D1_SCORING_FAILED, f"no issue-bearing clauses extracted for article {ev.side}")
            inp = [x["text"] if c.get("embedding_input") == "clause_text" else x["representation"] for x in cl]
            emb = enc.encode(inp, bs)
            issues = cluster_issues(cl, emb, float(c["within_article_merge_threshold"]))
            primary, tie = classify_issue_prominence(issues, c)
            sides[ev.side] = {"issues": issues, "primary": primary, "tie": tie, "ev": ev}
        IA, IB = sides["A"]["issues"], sides["B"]["issues"]
        cA = np.stack([x["centroid"] for x in IA])
        cB = np.stack([x["centroid"] for x in IB])
        sim = cos_matrix(cA, cB)
        thr = float(c["issue_match_threshold"])
        allowed = sim >= thr
        context_rejected: List[Dict[str, Any]] = []
        for i, a in enumerate(IA):
            for j, b in enumerate(IB):
                if not allowed[i, j]:
                    continue
                if not issues_contextually_compatible(a, b, c):
                    allowed[i, j] = False
                    context_rejected.append({
                        "issue_A": a["representation"], "issue_B": b["representation"],
                        "similarity": round(float(sim[i, j]), 4),
                        "reason": "no shared named entity or sufficient content-lemma overlap",
                    })
        pA, pB = sides["A"]["primary"], sides["B"]["primary"]
        primary_sim = float(sim[pA, pB])
        primary_match, matches = primary_first_issue_assignment(sim, allowed, pA, pB)
        mA = {i: (j, s) for i, j, s in matches}
        mB = {j: (i, s) for i, j, s in matches}
        unmatched_sub = (
            sum(1 for i, x in enumerate(IA) if i not in mA and x["prominence"] == "substantive")
            + sum(1 for j, x in enumerate(IB) if j not in mB and x["prominence"] == "substantive")
        )
        unmatched_pass = (
            sum(1 for i, x in enumerate(IA) if i not in mA and x["prominence"] == "passing")
            + sum(1 for j, x in enumerate(IB) if j not in mB and x["prominence"] == "passing")
        )
        shifts, meaningful = 0, 0
        matched_records = []
        for i, j, s in matches:
            pa, pb = IA[i]["prominence"], IB[j]["prominence"]
            if not (i == pA and j == pB) and ((pa == "passing") != (pb == "passing")):
                shifts += 1
            if pa in {"substantive", "primary"} or pb in {"substantive", "primary"}:
                meaningful += 1
            matched_records.append({
                "issue_A": IA[i]["representation"], "issue_B": IB[j]["representation"],
                "prominence_A": pa, "prominence_B": pb, "similarity": round(s, 4),
            })
        score, rationale = d1_anchor(
            primary_match, unmatched_sub, unmatched_pass, shifts, meaningful,
            int(c["meaningful_overlap_min_matches"]),
            int(c["multiple_passing_min_count_for_score_2"]),
        )

        def issue_out(ev: Evidence, x: Dict[str, Any]) -> Dict[str, Any]:
            sb = ev.sent_by_id()
            return {
                "representation": x["representation"], "prominence": x["prominence"],
                "n_sentences": x["n_sentences"], "n_paragraphs": x["n_paragraphs"],
                "longest_body_issue_span_words": x["longest_body_issue_span_words"],
                "in_headline": x["in_headline"], "in_lead": x["in_lead"],
                "evidence": [ev.span_record(sb[m["sid"]], m["char_start"], m["char_end"], "issue_clause") for m in x["members"][:6]],
            }

        evidence_spans = []
        for side in ("A", "B"):
            ev = sides[side]["ev"]
            for issue in sides[side]["issues"]:
                evidence_spans.extend(issue_out(ev, issue)["evidence"])
        rec.update({
            "status": STATUS_OK, "score": int(score), "rationale": rationale,
            "primary_angle_A": IA[pA]["representation"], "primary_angle_B": IB[pB]["representation"],
            "primary_angle_similarity_diagnostic": round(primary_sim, 4), "primary_angles_match": bool(primary_match),
            "primary_angle_tie_A": sides["A"]["tie"], "primary_angle_tie_B": sides["B"]["tie"],
            "matched_issues": matched_records,
            "matched_secondary_issues": [r for r in matched_records
                                         if r["prominence_A"] != "primary" and r["prominence_B"] != "primary"],
            "unmatched_issues_A": [issue_out(eA, x) for i, x in enumerate(IA) if i not in mA],
            "unmatched_issues_B": [issue_out(eB, x) for j, x in enumerate(IB) if j not in mB],
            "issues_A": [issue_out(eA, x) for x in IA], "issues_B": [issue_out(eB, x) for x in IB],
            "prominence_comparison": {
                "unmatched_substantive": unmatched_sub, "unmatched_passing": unmatched_pass,
                "prominence_shifts": shifts, "meaningful_overlaps": meaningful,
            },
            "context_check": {
                "enabled": bool(c.get("require_contextual_issue_match", True)),
                "min_shared_lemmas": int(c.get("context_min_shared_lemmas", 2)),
                "min_lemma_overlap": float(c.get("context_min_lemma_overlap", 0.5)),
                "rejected_similar_pairs": context_rejected,
            },
            "evidence_spans": evidence_spans,
            "note": "Embedding distances are diagnostics only; the anchor is assigned by the D1 decision rules.",
        })
    except ModuleFailure as mf:
        rec.update({"status": D1_SCORING_FAILED, "error": mf.message})
    except Exception as exc:
        rec.update({"status": D1_SCORING_FAILED, "error": f"{type(exc).__name__}: {exc}"})
    return rec


# --------------------------------------------------------------------------------------
# D2 - Actor Portrayal & Evaluative Stance (continuous 0-4)
# --------------------------------------------------------------------------------------

def _actor_identity_profile(ev: Evidence, aid: str) -> Dict[str, Any]:
    """Role and event context for one actor, used to verify cross-article identity.

    Plan Section 6.2 Step 2: identity must be supported by entity, role and event context;
    similar names or similar roles alone do not establish identity. This profile collects
    (a) explicit role/descriptor terms attached to the mentions and (b) the content lemmas
    of every sentence in which the actor occurs, which is the event context shared by two
    reports about the same event.
    """
    actor = ev.actors.get(aid, {})
    sb = ev.sent_by_id()
    role_parts: List[str] = []
    desc = ev.descriptors.get(aid, "")
    if desc:
        role_parts.append(desc)
    name_lemmas = {w for w in norm_key(actor.get("key", "")).split() if w}
    for sf in actor.get("surface_forms", []):
        name_lemmas |= {w for w in norm_key(sf).split() if w}
    event_lemmas: set = set()
    n_context_sentences = 0
    for m in ev.mentions:
        if m["actor_id"] != aid:
            continue
        s = sb.get(m["sid"])
        if s is None:
            continue
        n_context_sentences += 1
        head = s.span.doc[m["head_i"]]
        for ch in head.children:
            if ch.dep_ in {"appos", "compound", "amod"} and ch.pos_ in {"NOUN", "PROPN", "ADJ"}:
                role_parts.append(ch.text)
            if ch.dep_ == "prep" and ch.lower_ in {"of", "from", "at"}:
                role_parts.extend(g.text for g in ch.children if g.dep_ == "pobj")
        if head.dep_ == "appos" and head.head.pos_ in {"NOUN", "PROPN"}:
            role_parts.append(head.head.text)
        for t in s.span:
            if abs(t.i - head.i) <= 6 and t.pos_ in {"NOUN", "PROPN"} and t.lemma_.lower() in ROLE_NOUNS:
                role_parts.append(t.text)
            if t.pos_ in {"NOUN", "PROPN", "VERB", "ADJ"} and not t.is_stop and len(t.lemma_) > 2:
                lem = t.lemma_.lower()
                if lem not in name_lemmas:
                    event_lemmas.add(lem)
    role_terms = {
        w for w in norm_key(" ".join(role_parts)).split()
        if len(w) > 2 and w not in IDENTITY_STOPWORDS and w not in name_lemmas
    }
    return {
        "actor_id": aid, "type": actor.get("type"), "descriptor": desc,
        "role_terms": sorted(role_terms), "role_explicit": bool(role_terms),
        "role_category": role_category(" ".join(sorted(role_terms))) if role_terms else "unknown",
        "event_terms": sorted(event_lemmas), "n_context_sentences": n_context_sentences,
    }


def _identity_support(pa: Dict[str, Any], pb: Dict[str, Any], name_strength: str,
                      c: Dict[str, Any]) -> Dict[str, Any]:
    """Decide whether a name-level candidate has the role/event support the plan requires."""
    ev_a, ev_b = set(pa.get("event_terms", [])), set(pb.get("event_terms", []))
    role_a, role_b = set(pa.get("role_terms", [])), set(pb.get("role_terms", []))
    shared_event = ev_a & ev_b
    shared_role = role_a & role_b
    overlap = len(shared_event) / max(1, min(len(ev_a), len(ev_b)))
    min_shared = int(c.get("identity_min_shared_event_terms", 2))
    min_overlap = float(c.get("identity_min_event_overlap", 0.10))
    min_role = int(c.get("identity_min_shared_role_terms", 1))
    event_ok = len(shared_event) >= min_shared and (
        overlap >= min_overlap or len(shared_event) >= 2 * min_shared
    )
    role_ok = len(shared_role) >= min_role
    cat_a, cat_b = pa.get("role_category", "unknown"), pb.get("role_category", "unknown")
    categories_known = cat_a != "unknown" and cat_b != "unknown"
    categories_match = (not categories_known) or categories_compatible(cat_a, cat_b)
    role_conflict = bool(categories_known and not categories_match and not role_ok)
    require_context = bool(c.get("require_identity_role_event_support", True))

    if not require_context:
        accepted, reason = True, "context_support_disabled_ablation"
    elif not event_ok:
        accepted, reason = False, "insufficient_shared_event_context"
    elif role_conflict:
        # A conflicting known role category is not overridden by event overlap alone.
        # Shared role terms can still support identity when they meet the configured minimum.
        accepted, reason = False, "incompatible_role_context"
    else:
        accepted, reason = True, "entity_role_event_supported"
    confidence = (
        "high" if accepted and name_strength == "strong" and (role_ok or categories_match)
        else "verified" if accepted else "rejected"
    )
    return {
        "accepted": accepted, "reason": reason, "name_strength": name_strength, "confidence": confidence,
        "shared_event_terms": sorted(shared_event)[:20], "event_term_overlap": round(overlap, 4),
        "shared_role_terms": sorted(shared_role), "role_category_A": cat_a, "role_category_B": cat_b,
        "role_context_compatible": bool(categories_match), "role_conflict_flagged": role_conflict,
        "context_sentences_A": pa.get("n_context_sentences", 0), "context_sentences_B": pb.get("n_context_sentences", 0),
    }


def match_actors(eA: Evidence, eB: Evidence, c: Optional[Dict[str, Any]] = None
                 ) -> Tuple[List[Tuple[str, str, str]], List[Dict[str, Any]], Dict[str, Any]]:
    """Cross-article identity matching with ambiguity detection for both 1-to-many and many-to-1.

    Name equality, surname/initial variants and acronyms produce *candidates* only. A
    candidate becomes a shared actor only when role/event context supports identity
    (Plan Section 6.2 Step 2); otherwise it is rejected and reported.
    """
    c = c or DEFAULT_CONFIG["D2"]
    ambiguities: List[Dict[str, Any]] = []
    rejects: List[Dict[str, Any]] = []
    accepted_records: List[Dict[str, Any]] = []
    profile_a = {aid: _actor_identity_profile(eA, aid) for aid in eA.actors}
    profile_b = {bid: _actor_identity_profile(eB, bid) for bid in eB.actors}
    cand_map_a: Dict[str, List[Tuple[str, str]]] = {}
    for aid, a in eA.actors.items():
        cand: List[Tuple[str, str]] = []
        name_cands: List[Tuple[str, str, str]] = []
        for bid, b in eB.actors.items():
            method, strength = None, None
            if a["key"] == b["key"] and (a["type"] == b["type"] or len(a["key"].split()) >= 2):
                method = "exact_key"
                strength = "strong" if len(a["key"].split()) >= 2 else "medium"
            elif a["type"] == b["type"]:
                if a["type"] == "PERSON":
                    ka, kb = a["key"].split(), b["key"].split()
                    # Surname-only reports need independent role support and the
                    # existing event context gate. One-to-many matches remain ambiguous.
                    if min(len(ka), len(kb)) == 1 and max(len(ka), len(kb)) >= 2 and ka[-1] == kb[-1]:
                        if set(profile_a[aid]["role_terms"]) & set(profile_b[bid]["role_terms"]):
                            method, strength = "surname_with_shared_role", "weak"
                    if len(ka) >= 2 and len(kb) >= 2 and ka[-1] == kb[-1] and ka[0][0] == kb[0][0]:
                        # Require matching full first name when both are present
                        if len(ka[0]) > 1 and len(kb[0]) > 1 and ka[0] != kb[0]:
                            continue
                        method, strength = "person_name_variant", "weak"
                elif a["type"] == "ORG":
                    if (a.get("acronym") and a["acronym"] == b["key"]) or (b.get("acronym") and b["acronym"] == a["key"]):
                        method, strength = "acronym", "weak"
                elif a["type"] == "COLLECTIVE":
                    ka, kb = a["key"].split(), b["key"].split()
                    if ka[-1] == kb[-1] and (len(ka) == 1 or len(kb) == 1):
                        method, strength = "collective_head_variant", "weak"
            if method is None or strength is None:
                continue
            name_cands.append((bid, method, strength))
        for bid, method, strength in name_cands:
            support = _identity_support(profile_a[aid], profile_b[bid], strength, c)
            record = {"actor_A": aid, "actor_B": bid, "method": method, **support}
            if support["accepted"]:
                cand.append((bid, method))
                accepted_records.append(record)
            else:
                rejects.append(record)
        cand_map_a[aid] = cand

    # Detect many-to-one collisions on B
    rev_b: Dict[str, List[str]] = {}
    for aid, cands in cand_map_a.items():
        if len(cands) == 1:
            rev_b.setdefault(cands[0][0], []).append(aid)

    ambig_a = set()
    ambig_b = set()
    for aid, cands in cand_map_a.items():
        if len(cands) > 1:
            ambig_a.add(aid)
            ambiguities.append({"actor_A": aid, "candidates_B": [c[0] for c in cands], "decision": "kept_separate"})
    for bid, a_list in rev_b.items():
        if len(a_list) > 1:
            ambig_b.add(bid)
            for aid in a_list:
                ambig_a.add(aid)
            ambiguities.append({"actors_A": sorted(a_list), "candidate_B": bid, "decision": "kept_separate_many_to_one"})

    matches: List[Tuple[str, str, str]] = []
    for aid, cands in cand_map_a.items():
        if len(cands) == 1 and aid not in ambig_a and cands[0][0] not in ambig_b:
            matches.append((aid, cands[0][0], cands[0][1]))
    verification = {
        "policy": "entity + role/event context (Plan Section 6.2 Step 2); name or role similarity alone is not identity",
        "require_context_support": bool(c.get("require_identity_role_event_support", True)),
        "min_shared_event_terms": int(c.get("identity_min_shared_event_terms", 2)),
        "min_event_overlap": float(c.get("identity_min_event_overlap", 0.10)),
        "accepted": accepted_records,
        "rejected_candidates": rejects,
        "rejected_count": len(rejects),
        "actor_profiles": {
            "A": {aid: {k: p[k] for k in ("type", "descriptor", "role_terms", "role_category", "n_context_sentences")}
                  for aid, p in profile_a.items()},
            "B": {bid: {k: p[k] for k in ("type", "descriptor", "role_terms", "role_category", "n_context_sentences")}
                  for bid, p in profile_b.items()},
        },
    }
    return matches, ambiguities, verification


def _masked_span_text(ev: Evidence, s: Sent, start: int, end: int,
                      placeholder: str = "[quote omitted]") -> str:
    """Mask direct/indirect quoted ranges so source words are not scored as the narrator's
    own evaluation. Quoted material is replaced with a neutral placeholder instead of being
    deleted, so the surrounding narrator clause stays grammatical for the ABSA model."""
    field_str = ev.field_text(s.field)
    blocked: List[Tuple[int, int]] = list(s.quote_ranges)
    for att in ev.attributions:
        if att.get("sid") == s.sid and att.get("type") != "direct":
            cs, ce = att.get("content_char_start"), att.get("content_char_end")
            if cs is not None and ce is not None:
                blocked.append((int(cs), int(ce)))
    merged: List[Tuple[int, int]] = []
    for a, b in sorted(blocked):
        lo, hi = max(a, start), min(b, end)
        if lo >= hi:
            continue
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    if not merged:
        return field_str[start:end].strip()
    parts: List[str] = []
    cur = start
    for lo, hi in merged:
        if cur < lo:
            parts.append(field_str[cur:lo])
        parts.append(f" {placeholder} ")
        cur = max(cur, hi)
    if cur < end:
        parts.append(field_str[cur:end])
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def _portrayal_decision(signals: List[str], reason_hint: str, c: Dict[str, Any]) -> Dict[str, Any]:
    if not c.get("require_characterizing_evidence", True):
        return {"accepted": True, "signals": signals, "reason": "characterization_validation_disabled"}
    if len(signals) >= int(c.get("min_characterizing_signals", 1)):
        return {"accepted": True, "signals": signals, "reason": "characterizing_evidence"}
    return {"accepted": False, "signals": signals, "reason": reason_hint}


def characterizing_evidence(ev: Evidence, s: Sent, m: Dict[str, Any], actor_id: str,
                           c: Dict[str, Any]) -> Dict[str, Any]:
    """Decide whether a mention's clause actually characterizes the actor.

    Plan Section 6.2 Step 3 admits passages that characterize, evaluate, praise, criticize,
    defend, blame, question or otherwise describe the actor. A sentence that merely contains
    the actor — locative reference, attendee list, possessor, or the subject of a reporting
    verb — is not portrayal evidence, even though ABSA can return a polarity for it.
    """
    head = s.span.doc[m["head_i"]]
    signals: List[str] = []
    predicate_i: Optional[int] = None
    reason_hint = "no_characterizing_predicate"

    # 1. Role/appositive/attributive description of the actor itself.
    if c.get("allow_role_descriptor_as_portrayal", True):
        appos = next((ch for ch in head.children if ch.dep_ == "appos"), None)
        if appos is not None:
            signals.append("role_or_appositive_description")
            predicate_i = appos.i
        elif head.dep_ == "appos" and head.head.pos_ in {"NOUN", "PROPN"}:
            signals.append("role_or_appositive_description")
            predicate_i = head.head.i
        else:
            for ch in head.children:
                if ch.dep_ in {"amod", "compound"} and (
                    ch.lemma_.lower() in EVALUATIVE_ADJECTIVES
                    or ch.text.lower() in EVALUATIVE_ADJECTIVES
                    or ch.lemma_.lower() in ROLE_NOUNS
                    or ch.lemma_.lower() in TRAIT_NOUNS
                ):
                    signals.append("actor_descriptor_modifier")
                    predicate_i = ch.i
                    break

    gov = head.head if head.dep_ != "ROOT" else None
    if head.dep_ in {"nsubj", "nsubjpass"} and gov is not None:
        vlemma = gov.lemma_.lower()
        # 2. Passive actor with an evaluative/legal verb describes the actor's situation.
        if head.dep_ == "nsubjpass" and vlemma in EVALUATIVE_VERBS:
            signals.append("evaluative_attribution")
            predicate_i = gov.i if predicate_i is None else predicate_i
        # Actor as the subject of a fate/status verb describes the actor's situation
        # ("the workers died", "the minister resigned").
        if head.dep_ == "nsubj" and vlemma in INTRANSITIVE_STATUS_VERBS:
            signals.append("actor_status_description")
            predicate_i = gov.i if predicate_i is None else predicate_i
        # A grounded subject + situation object describes the actor's circumstances
        # (e.g. "the company faces losses"). Do not accept arbitrary action verbs.
        if head.dep_ == "nsubj" and vlemma in {"face", "experience", "encounter", "undergo",
                                               "endure", "overcome", "bear", "sustain"}:
            situation = next((ch for ch in gov.children
                              if ch.dep_ in {"dobj", "obj", "attr"}
                              and ch.lemma_.lower() in ACTOR_SITUATION_NOUNS), None)
            if situation is not None:
                signals.append("actor_situation_description")
                predicate_i = gov.i if predicate_i is None else predicate_i
        # 3. Copular or complement description: "X is a veteran", "X remains defiant".
        for comp in [ch for ch in gov.children if ch.dep_ in {"acomp", "attr", "oprd"}]:
            clem = comp.lemma_.lower()
            descriptive = (
                clem in EVALUATIVE_ADJECTIVES or clem in TRAIT_NOUNS
                or vlemma in DESCRIPTIVE_COPULAS or gov.pos_ == "AUX"
            )
            if descriptive and not comp.like_num and comp.pos_ in {"ADJ", "NOUN", "PROPN"}:
                signals.append("copular_or_complement_description")
                predicate_i = comp.i if predicate_i is None else predicate_i
                break
        if not signals and vlemma in REPORTING_VERBS:
            reason_hint = "reporting_verb_subject_only"
        elif not signals and vlemma in {"be", "have", "do"}:
            reason_hint = "copular_without_description"
    elif gov is not None and head.dep_ in {"dobj", "obj", "pobj", "dative", "oprd", "attr"}:
        verb = gov if gov.pos_ in {"VERB", "AUX"} else gov.head
        vlemma = verb.lemma_.lower()
        # 4. Actor as the patient/object of an evaluative verb: "police arrested X",
        # "critics accused X", "the report praised X".
        if vlemma in EVALUATIVE_VERBS:
            signals.append("evaluative_attribution")
            predicate_i = verb.i if predicate_i is None else predicate_i
        elif vlemma in REPORTING_VERBS:
            reason_hint = "object_of_reporting_verb_only"
        else:
            reason_hint = "parent_verb_not_characterizing"
    elif head.dep_ in {"pobj", "poss", "compound", "nmod", "conj", "nummod"}:
        # 5. Circumstantial, possessive or list mention (locations, attendees, owners).
        reason_hint = "circumstantial_or_listed_mention"

    decision = _portrayal_decision(signals, reason_hint, c)
    decision.update({
        "predicate_i": predicate_i, "dependency": head.dep_, "head": head.text,
        "actor_id": actor_id, "has_descriptor": bool(ev.descriptors.get(actor_id)),
    })
    return decision


def portrayal_provenance(ev: Evidence, s: Sent, mention: Dict[str, Any],
                         predicate_i: Optional[int]) -> Dict[str, Any]:
    mention_voice = SharedNLP.provenance(ev, s, mention["char_start"], mention["char_end"])
    if predicate_i is None:
        return mention_voice
    predicate = s.span.doc[predicate_i]
    start = s.base + predicate.idx
    predicate_voice = SharedNLP.provenance(ev, s, start, start + len(predicate.text))
    if predicate_voice["provenance"] == "speaker":
        # The speaker noun phrase is the narrator's wording, not attributed content.
        predicate_voice = {"provenance": "narrator", "speaker": None}
    if (predicate_voice["provenance"] == "narrator"
            and mention_voice["provenance"] not in {"narrator", "speaker"}):
        return {"provenance": "unclear", "speaker": mention_voice.get("speaker")}
    return predicate_voice


def span_for_mention(ev: Evidence, s: Sent, m: Dict[str, Any], c: Dict[str, Any],
                    predicate_i: Optional[int] = None) -> Tuple[int, int]:
    if s.n_tokens <= int(c["max_span_tokens"]):
        txt = ev.field_text(s.field)[s.start:s.end]
        lead = len(txt) - len(txt.lstrip())
        return s.start + lead, s.start + len(txt.rstrip())
    w = int(c["window_tokens"])
    head = s.span.doc[m["head_i"]]
    lo = max(s.span.start, head.i - w)
    hi = min(s.span.end, head.i + w + 1)
    # Keep the characterizing predicate in the window; a window that clips it would send
    # the ABSA model text that does not contain the evaluation being scored.
    if predicate_i is not None:
        pi = int(predicate_i)
        if pi < lo:
            lo = max(s.span.start, pi - 6)
        elif pi >= hi:
            hi = min(s.span.end, pi + 7)
    return tok_range(list(s.span.doc[lo:hi]), s.base)


def d2_formula(polA: Dict[str, float], polB: Dict[str, float], multiplier: float = 2.0) -> Tuple[float, Dict[str, float]]:
    shared = sorted(set(polA) & set(polB))
    if not shared:
        raise ValueError("no comparable actors")
    diffs = {a: abs(polA[a] - polB[a]) for a in shared}
    d2 = multiplier * float(np.mean(list(diffs.values())))
    return float(min(max(d2, 0.0), 4.0)), diffs


def score_actor_portrayal_0_to_4(eA: Evidence, eB: Evidence, cfg: Dict[str, Any], registry: ModelRegistry) -> Dict[str, Any]:
    c = cfg["D2"]
    rec: Dict[str, Any] = {
        "dimension": "D2", "scale": "0-4", "status": D2_SCORING_FAILED, "score": None,
        "aggregation": "median_within_actor_then_mean_across_actors",
        "scale_multiplier": c["scale_multiplier"], "narrator_authored_primary": True,
        "quoted_evidence_separate": True,
    }
    try:
        matches, ambig, identity = match_actors(eA, eB, c)
        rec["actor_matching"] = {
            "matches": [{"actor_A": a, "actor_B": b, "method": m} for a, b, m in matches],
            "ambiguities_kept_separate": ambig,
            "actors_A": len(eA.actors), "actors_B": len(eB.actors),
            "identity_verification": identity,
        }
        if not matches:
            if identity.get("rejected_count") or ambig:
                # Plan Section 9.2: actor identity matching that fails is D2_SCORING_FAILED,
                # never a valid N/A. N/A is only for successful matching with no shared actors.
                raise ModuleFailure(
                    D2_SCORING_FAILED,
                    "actor candidates exist but none could be identity-verified from entity, role and "
                    f"event context (rejected_candidates={identity.get('rejected_count', 0)}, "
                    f"ambiguities={len(ambig)}); no shared actors is not established",
                )
            rec.update({
                "status": STATUS_NA, "qc_code": D2_NA_VALID, "score": None, "shared_actor_ids": [],
                "shared_actor_count": 0, "comparable_actor_count": 0,
                "verified_absence": {
                    "reason": "actor extraction and cross-article matching completed; no shared actors",
                    "actors_A": sorted(eA.actors), "actors_B": sorted(eB.actors),
                    "identity_verification": "no cross-article name/alias candidates were produced",
                },
                "evidence_spans": [],
            })
            return rec
        spans: Dict[str, Dict[str, List[Dict[str, Any]]]] = {"A": {}, "B": {}}
        separate: List[Dict[str, Any]] = []
        skipped_spans: List[Dict[str, Any]] = []
        rejected_portrayals: List[Dict[str, Any]] = []
        signal_counts: Dict[str, int] = {}
        require_char = bool(c.get("require_characterizing_evidence", True))
        mask_quotes = bool(c.get("mask_quoted_text_in_narrator_spans", True))
        for side, ev, idx in (("A", eA, 0), ("B", eB, 1)):
            sb = ev.sent_by_id()
            for mt in matches:
                actor_local = mt[idx]
                canon = mt[0]
                seen_windows = set()
                for m in ev.mentions:
                    if m["actor_id"] != actor_local:
                        continue
                    s = sb[m["sid"]]
                    char = characterizing_evidence(ev, s, m, actor_local, c)
                    if require_char and not char["accepted"]:
                        rejected_portrayals.append({
                            "side": side, "actor_id": canon, "sid": m["sid"], "surface": m["surface"],
                            "reason": char["reason"], "signals": char["signals"],
                            "dependency": char.get("dependency"), "head": char.get("head"),
                            "sentence_text": s.text.strip(),
                        })
                        continue
                    prov = portrayal_provenance(ev, s, m, char.get("predicate_i"))
                    for sig in char["signals"]:
                        signal_counts[sig] = signal_counts.get(sig, 0) + 1
                    a0, a1 = span_for_mention(ev, s, m, c, char.get("predicate_i"))
                    win_key = (m["sid"], a0, a1)
                    if win_key in seen_windows:
                        continue
                    source_txt = ev.field_text(s.field)[a0:a1].strip()
                    masked = prov["provenance"] == "narrator" and mask_quotes
                    span_txt = (
                        _masked_span_text(ev, s, a0, a1, str(c.get("quote_mask_placeholder", "[quote omitted]")))
                        if masked else source_txt
                    )
                    counted_text = span_txt.replace(str(c.get("quote_mask_placeholder", "[quote omitted]")), " ") if masked else span_txt
                    if word_count(counted_text) < int(c.get("min_scored_span_words", 3)):
                        # Not silently dropped: an unscoreable span is recorded, and the actor
                        # is reported as having no valid narrator-authored span.
                        skipped_spans.append({
                            "side": side, "actor_id": canon, "sid": m["sid"],
                            "reason": ("insufficient_narrator_text_after_quote_masking"
                                       if masked else "insufficient_span_text"),
                            "source_text": source_txt, "scored_text": span_txt, **prov,
                        })
                        continue
                    ev_rec = ev.span_record(s, a0, a1, "actor_portrayal_span", target=m["surface"], **prov)
                    ev_rec["scored_text"] = span_txt
                    ev_rec["source_text"] = source_txt
                    ev_rec["characterization_signals"] = char["signals"]
                    item = {
                        "actor_id": canon, "aspect": m["surface"], "sid": m["sid"],
                        "span_start": a0, "span_end": a1, "text": span_txt, **prov,
                        "evidence": ev_rec,
                    }
                    primary = prov["provenance"] == "narrator" or (prov["provenance"] == "speaker" and not c["exclude_speaker_only_mentions"])
                    if primary:
                        seen_windows.add(win_key)
                        spans[side].setdefault(canon, []).append(item)
                    else:
                        separate.append({**item, "side": side, "excluded_from_primary": prov["provenance"]})

        # Attach the portrayal-gate record before the comparability check: rejected and
        # unscoreable spans are the diagnosis when D2 fails, so they must survive failure.
        rec["portrayal_validation"] = {
            "enabled": require_char,
            "policy": ("span must contain a characterizing predicate, role/appositive descriptor or "
                       "evaluative attribution about the actor (Plan Section 6.2 Step 3)"),
            "min_signals": int(c.get("min_characterizing_signals", 1)),
            "accepted_signal_counts": dict(sorted(signal_counts.items())),
            "rejected_span_count": len(rejected_portrayals),
            "rejected_spans": rejected_portrayals[:100],
            "rejected_spans_truncated": max(0, len(rejected_portrayals) - 100),
        }
        rec["unscored_span_count"] = len(skipped_spans)
        rec["unscored_spans"] = skipped_spans

        jac = float(c["near_duplicate_jaccard"])
        removed = 0
        for side in ("A", "B"):
            for aid, items in spans[side].items():
                kept: List[Dict[str, Any]] = []
                for it in items:
                    if any(norm_key(it["text"]) == norm_key(k["text"]) or token_jaccard(it["text"], k["text"]) >= jac for k in kept):
                        removed += 1
                        continue
                    kept.append(it)
                spans[side][aid] = kept

        to_score = [(side, it) for side in ("A", "B") for items in spans[side].values() for it in items]
        shared_ids = [m[0] for m in matches]
        input_coverage = {side: set(spans[side]) for side in ("A", "B")}
        comparable_inputs = input_coverage["A"] & input_coverage["B"]
        rec["shared_actor_ids"] = shared_ids
        rec["comparable_actor_count"] = len(comparable_inputs)
        rec["shared_actor_count"] = len(shared_ids)
        rec["actors_without_scorable_narrator_span"] = [
            {"actor_id": a, "has_valid_narrator_span_A": a in input_coverage["A"],
             "has_valid_narrator_span_B": a in input_coverage["B"]}
            for a in shared_ids if a not in comparable_inputs
        ]
        rec["source_attributed_portrayals"] = [
            {"side": it["side"], "actor_id": it["actor_id"], "provenance": it["provenance"],
             "speaker": it.get("speaker"), "polarity": None, "evidence": it["evidence"]}
            for it in separate
        ]
        if not comparable_inputs:
            rec["qc_code"] = NO_COMPARABLE_PORTRAYAL
            raise ModuleFailure(
                D2_SCORING_FAILED,
                "shared actors exist but no shared actor has a valid narrator-authored portrayal span in both articles; neutral is not inferred",
            )
        absa = registry.absa()
        bs = int(cfg["runtime"]["batch_size"])
        primary_items = [it for _, it in to_score if it["actor_id"] in comparable_inputs]
        if primary_items:
            probs = absa.predict([it["text"] for it in primary_items], [it["aspect"] for it in primary_items], bs)
            if len(probs) != len(primary_items):
                raise ModuleFailure(D2_SCORING_FAILED, "ABSA prediction count does not match the input count")
            for it, p in zip(primary_items, probs):
                if not all(math.isfinite(v) for v in p.values()):
                    raise ModuleFailure(D2_SCORING_FAILED, "non-finite ABSA probabilities")
                it["probabilities"] = {k: round(v, 6) for k, v in p.items()}
                it["polarity"] = float(p["positive"] - p["negative"])
                it["evidence"]["probabilities"] = it["probabilities"]
                it["evidence"]["polarity"] = round(it["polarity"], 6)

        pol = {"A": {}, "B": {}}
        for side in ("A", "B"):
            for aid, items in spans[side].items():
                vals = [it["polarity"] for it in items if "polarity" in it]
                if vals:
                    pol[side][aid] = float(np.median(vals))

        comparable = [a for a in shared_ids if a in pol["A"] and a in pol["B"]]
        not_comparable = rec["actors_without_scorable_narrator_span"]
        if not comparable:
            raise ModuleFailure(
                D2_SCORING_FAILED,
                "shared actors exist but no shared actor has a valid narrator-authored portrayal span in both articles; neutral is not inferred",
            )
        policy = str(c.get("partial_actor_policy", "score_comparable_actors"))
        if not_comparable and policy != "score_comparable_actors":
            raise ModuleFailure(
                D2_SCORING_FAILED,
                f"shared actor(s) {[x['actor_id'] for x in not_comparable]} lack valid narrator-authored portrayal spans in both articles",
            )

        d2, diffs = d2_formula(
            {a: pol["A"][a] for a in comparable},
            {a: pol["B"][a] for a in comparable},
            float(c["scale_multiplier"]),
        )
        dec = int(c["decimals"])
        rec.update({
            "status": STATUS_OK, "score": round(d2, dec), "score_unrounded": d2,
            "comparable_actor_ids": comparable,
            "actor_polarities_A": {a: round(pol["A"][a], 6) for a in comparable},
            "actor_polarities_B": {a: round(pol["B"][a], 6) for a in comparable},
            "actor_absolute_differences": {a: round(v, 6) for a, v in diffs.items()},
            "mean_absolute_difference": round(float(np.mean(list(diffs.values()))), 6),
            "duplicate_spans_removed": removed,
            "partial_actor_policy": policy,
            "evidence_spans": [it["evidence"] for side in ("A", "B") for a in comparable for it in spans[side].get(a, [])],
            "absa_model": absa.describe(),
        })
    except ModuleFailure as mf:
        rec.update({"status": D2_SCORING_FAILED, "score": None, "error": mf.message})
    except Exception as exc:
        rec.update({"status": D2_SCORING_FAILED, "score": None, "error": f"{type(exc).__name__}: {exc}"})
    return rec


# --------------------------------------------------------------------------------------
# D3 - Responsibility Attribution
# --------------------------------------------------------------------------------------

def _subtree_text(ev: Evidence, s: Sent, tok) -> Tuple[str, int, int]:
    toks = [t for t in tok.subtree if t.dep_ != "punct"]
    if not toks:
        return "", 0, 0
    a, b = tok_range(toks, s.base)
    return ev.field_text(s.field)[a:b], a, b


ATTRIBUTION_TAIL = re.compile(
    r",?\s*(?:\b[\w'-]+\s+){0,4}(?:said|says|added|noted|claimed|alleged|told [\w\s]{1,20})\s*[.,]?\s*$",
    re.I,
)


def _np_text(ev: Evidence, s: Sent, tok) -> str:
    drop = set()
    for c in tok.children:
        if c.dep_ in {"relcl", "acl", "appos", "punct"}:
            drop.update(x.i for x in c.subtree)
    toks = [t for t in tok.subtree if t.i not in drop and t.dep_ != "punct"]
    if not toks:
        return tok.text
    a, b = tok_range(toks, s.base)
    return ev.field_text(s.field)[a:b]


def _stance(s: Sent, verb, extra_neg: bool = False) -> str:
    clause_tokens = list(verb.subtree) if getattr(verb, "subtree", None) is not None else list(s.span)
    words = {t.lower_ for t in clause_tokens}
    neg = extra_neg or any(c.dep_ == "neg" for c in verb.children) or any(
        c.dep_ == "neg" for c in verb.head.children if verb.dep_ in {"xcomp", "acomp"}
    )
    head = verb
    for _ in range(4):
        if head.lemma_.lower() in DENIAL_VERBS:
            return "denied"
        if head.head is head:
            break
        head = head.head
    if neg:
        return "denied"
    if words & ALLEGATION_MARKERS:
        return "alleged"
    if words & UNCERTAINTY_MARKERS:
        return "uncertain"
    return "asserted"


def _infer_omission_outcome(ev: Evidence, s: Sent, verb_tok, xc) -> str:
    """Derive an outcome string for omission claims from complement/context when explicit
    'for <outcome>' is absent, so omission claims remain scorable."""
    for p in verb_tok.children:
        if p.dep_ == "prep" and p.lower_ in {"for", "in", "on", "to"}:
            pobjs = [x for x in p.children if x.dep_ == "pobj"]
            if pobjs:
                return _np_text(ev, s, pobjs[0])
    if verb_tok.head is not None and verb_tok.head is not verb_tok:
        h = verb_tok.head
        if h.dep_ in {"advcl", "relcl"} and h.head is not None and h.head.pos_ in {"NOUN", "PROPN"}:
            return _np_text(ev, s, h.head)
        if h.pos_ == "VERB":
            h_subjp = next((c for c in h.children if c.dep_ == "nsubjpass"), None)
            h_subj = next((c for c in h.children if c.dep_ == "nsubj"), None)
            if h_subjp is not None and h_subjp is not next((c for c in verb_tok.children if c.dep_ in {"nsubj", "nsubjpass"}), None):
                return _np_text(ev, s, h_subjp)
            if h_subj is not None and h_subj is not next((c for c in verb_tok.children if c.dep_ in {"nsubj", "nsubjpass"}), None):
                return _np_text(ev, s, h_subj)
    # The xcomp is the omitted action (e.g. "failed to maintain the drainage system"),
    # not the consequence. Treating it as an outcome confuses the responsible action with
    # what happened as a result. An explicit resultative follow-up may be linked later.
    return ""


D3_REFERENTIAL_ONLY_OUTCOMES = {
    "it", "this", "that", "they", "them", "he", "she", "we", "us", "i", "you",
    "it is", "this is", "that is", "they are", "it was", "this was", "that was",
    "the company", "company", "the government", "government", "the bank", "bank",
    "the people", "people", "shareholders", "workers", "employees", "officials",
    "the authorities", "authorities",
}


D3_GENERIC_OUTCOME_NOUNS = {
    "project", "film", "report", "situation", "issue", "matter", "thing", "things", "decision", "case",
    "plan", "country", "result", "results", "way", "time", "fact", "reason", "move", "step", "work", "role",
    "system", "process", "one", "ones", "lot", "part", "side", "point", "year", "years", "day", "days",
}

# Concrete event/consequence nouns that can be meaningful outcomes even when a short
# syntactic complement contains only one informative token. This is deliberately narrow;
# it does not make arbitrary abstract nouns valid outcomes.
D3_CONSEQUENCE_SINGLETONS = {
    "death", "deaths", "fatality", "fatalities", "casualty", "casualties", "injury", "injuries",
    "flood", "flooding", "waterlogging", "landslide", "collapse", "explosion", "fire", "crash",
    "collision", "displacement", "evacuation", "homelessness", "unemployment", "bankruptcy",
    "shortage", "starvation", "hunger", "outage", "blackout", "contamination", "pollution",
    "destruction", "damage", "disruption", "delay", "delays", "loss", "losses", "recession",
    "drought", "disease", "epidemic", "pandemic", "injury", "injuries", "shutdown", "closure",
}

D3_ANAPHORIC_RESULTATIVE_RE = re.compile(
    r"^\s*(?:this|that|these|those|it)\b(?:\s+(?:in turn|ultimately|then|also))?"
    r"(?:\s+(?:[a-z][\w'-]*)){0,3}?"
    r"(?:\s+(?:has|have|had|will|would|can|could|may|might))?\s+"
    r"(?P<cue>led\s+to|leads?\s+to|lead\s+to|resulted?\s+in|results?\s+in|"
    r"caused?|triggered?|prompted?|produced?|created?|left|leaves|forced?|contributed\s+to)"
    r"\s+(?P<outcome>.+?)\s*[.!?\"]*$", re.I)
D3_DISCOURSE_RESULTATIVE_RE = re.compile(
    r"^\s*(?:as\s+a\s+result|consequently|therefore|thus|for\s+this\s+reason)"
    r"\s*[,;:]?\s+(?P<outcome>.+?)\s*[.!?\"]*$", re.I)
D3_FRAGMENT_END_WORDS = {
    "was", "were", "is", "are", "be", "been", "being", "to", "of", "in", "on", "at", "by", "for", "with", "from",
    "and", "or", "but", "the", "a", "an", "that", "which", "who", "as", "than", "has", "have", "had", "will", "would",
    "allegedly", "reportedly", "also", "not",
}
D3_TIME_ONLY_OUTCOME_RE = re.compile(
    r"^(?:by|on|at|during|before|after|until|since)\s+(?:(?:this|next|last)\s+)?"
    r"(?:(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)(?:\s+(?:morning|afternoon|evening|night))?"
    r"|(?:morning|afternoon|evening|night|noon|midnight|week|month|year|day)"
    r"|\d{1,2}(?:st|nd|rd|th)?(?:\s+[a-z]+)?|the\s+end(?:\s+of\s+the\s+\w+)?)$", re.I)
D3_HYBRID_TRIGGER_RE = re.compile(
    r"\b(caus(?:e|ed|es|ing)|trigger(?:ed|s)?|spark(?:ed|s)?|lead(?:s|ing)?|led|result(?:s|ed|ing)?|"
    r"contribut(?:e|ed|es|ing)|stem(?:s|med)?|aris(?:e|es|ing)|arose|responsib(?:le|ility)|blam(?:e|ed)|"
    r"accus(?:e|ed)|fail(?:s|ed|ure|ures|ing)?|neglect(?:s|ed|ing)?|ignor(?:e|ed|es|ing)|overlook(?:ed|s|ing)|"
    r"refus(?:e|ed|es|ing)|withhold(?:s|held|ing)?|delay(?:s|ed|ing)?|prevent(?:s|ed|ing)?|avert(?:s|ed|ing)?|"
    r"worsen(?:s|ed|ing)?|exacerbat(?:e|ed|es|ing)|damage(?:s|d|ing)?|destroy(?:s|ed|ing)?|disrupt(?:s|ed|ing)?|"
    r"shortage|absence|inability|negligence|mismanagement|inadequate|due to|because of|owing to)\b", re.I
)
D3_HYBRID_RELATION_LEMMAS = {
    "cause", "trigger", "spark", "fuel", "prompt", "ignite", "worsen", "exacerbate", "create", "produce",
    "induce", "precipitate", "aggravate", "lead", "contribute", "stem", "result", "arise", "prevent",
    "avert", "stop", "avoid", "mitigate", "force", "leave", "kill", "injure", "wound", "displace",
    "destroy", "shut", "close", "halt", "disrupt", "strand", "trap", "deport", "block", "delay",
    "undermine", "damage", "cost", "fail", "neglect", "ignore", "overlook", "refuse", "withhold", "obstruct",
}
D3_HYBRID_OMISSION_LEMMAS = {"fail", "neglect", "ignore", "overlook", "refuse", "withhold", "delay", "block", "obstruct"}

_ATTRIB_VERBS = (r"said|says|told|tells|added|adds|noted|notes|confirmed|stated|explained|claimed|warned|"
                 r"observed|argued|alleged|mentioned|stressed|emphasi[sz]ed|asserted|declared|announced|"
                 r"acknowledged|admitted|insisted|reported|wrote|remarked|cautioned|pointed out")
_ATTRIB_FRAME = re.compile(
    r"^(?P<who>[^.;:?!]{2,140}?)\s+(?P<verb>" + _ATTRIB_VERBS + r")\b(?:\s+(?:that|last night|today|yesterday|on \w+|in a statement))*[,:]?\s+(?P<rest>.+)$",
    re.I | re.S)
_ACCORDING_TO = re.compile(r"^according to\b[^,]{1,120},\s*(?P<rest>.+)$", re.I | re.S)
_LEADING_DISCOURSE = re.compile(r"^(?:however|moreover|meanwhile|furthermore|also|but|and|yet|still|thus|therefore|"
                                r"in addition|on the other hand|as a result)\s*,?\s+", re.I)
_TRAILING_HEDGE = re.compile(r",?\s*(?:allegedly|reportedly|apparently|reportedly|he said|she said|officials said)\s*[.,]?\s*$", re.I)
_REFERENTIAL_START = re.compile(r"^(?:i|i'm|i've|i'd|we|we're|we've|you|my|our|your|it|this|that|these|those|they|he|she|them|their|his|her|its)\b", re.I)


def clean_outcome(text: Any) -> Dict[str, Any]:
    """Separate the consequence from the reporting clause, speaker, discourse marker and hedge that the
    syntactic subtree can drag into an outcome string. Nothing is discarded silently: whatever is
    removed is returned so it can be audited next to the consequence."""
    raw = str(text or "").strip()
    out = raw
    removed: List[Dict[str, str]] = []
    out = out.lstrip("\"\u201c\u2018' ").strip()
    for _ in range(3):
        m = _LEADING_DISCOURSE.match(out)
        if m:
            removed.append({"kind": "discourse_marker", "text": m.group(0).strip()})
            out = out[m.end():]
            continue
        m = _ACCORDING_TO.match(out)
        if m:
            removed.append({"kind": "according_to_attribution", "text": out[:len(out) - len(m.group("rest"))].strip(" ,")})
            out = m.group("rest")
            continue
        m = _ATTRIB_FRAME.match(out)
        if m and re.search(r"[A-Z]", m.group("who")) and len(m.group("who").split()) <= 22:
            removed.append({"kind": "reporting_clause", "text": out[:m.start("rest")].strip(" ,:")})
            out = m.group("rest")
            continue
        break
    m = _TRAILING_HEDGE.search(out)
    if m:
        removed.append({"kind": "trailing_hedge_or_tag", "text": m.group(0).strip(" ,.")})
        out = out[:m.start()]
    out = out.strip(" ,;:\"\u201d\u2019'")
    return {"raw": raw, "consequence": out, "removed": removed}


def outcome_is_specific(text: Any) -> bool:
    """A usable D3 outcome is a self-contained consequence (an event, loss, change or state) after the
    speaker, reporting clause and hedges are separated off. Pronoun-led, first-person, demonstrative,
    truncated, actor-only, entity-only and generic-noun outcomes are unavailable for cross-article matching.

    A rejected outcome is not evidence of a distinct outcome; it stays unavailable until the extractor
    supplies a specific consequence."""
    cleaned = clean_outcome(text)
    raw = cleaned["consequence"]
    if not raw:
        return False
    key = norm_key(raw)
    if not key or key in D3_REFERENTIAL_ONLY_OUTCOMES:
        return False
    if D3_TIME_ONLY_OUTCOME_RE.fullmatch(raw):
        return False        # a temporal deadline is not an outcome
    tokens = outcome_terms(raw)
    if not tokens:
        return False
    if len(tokens) == 1 and next(iter(tokens)) in D3_REFERENTIAL_ONLY_OUTCOMES:
        return False
    if re.fullmatch(r"(?:it|this|that|they|he|she|we|they)\s+(?:is|are|was|were|will be)", raw, re.I):
        return False
    if _REFERENTIAL_START.match(raw):
        return False        # "I'm not afraid", "That dependence is ...", "It also dismissed ...": no stable referent
    if re.match(r"^to\s+\w+", raw, re.I):
        return False        # a bare infinitive purpose clause is not a consequence
    last = re.findall(r"[\w'-]+", raw.lower())[-1:]
    if last and last[0] in D3_FRAGMENT_END_WORDS:
        return False        # truncated clause: "Zubeen was", "extensive damage was"
    content = {t for t in tokens if t not in D3_GENERIC_OUTCOME_NOUNS}
    if not content:
        return False        # "the project", "the film"
    if len(content) == 1 and len(raw.split()) <= 2 and raw[:1].isupper() and raw.split()[-1][:1].isupper():
        return False        # a bare proper name ("Bangladesh") is an entity, not an outcome
    if len(content) < 2 and len(raw.split()) <= 2 and not re.search(r"\d", raw):
        # Permit only a deliberately curated concrete event/consequence noun; do not
        # generalise this exception to arbitrary abstract nouns or entity mentions.
        if not (len(content) == 1 and next(iter(content)) in D3_CONSEQUENCE_SINGLETONS):
            return False
    return True


def extract_resultative_outcome(text: Any) -> Optional[Dict[str, Any]]:
    """Extract a consequence from an explicit resultative follow-up sentence.

    Accepted forms are intentionally explicit. The caller must still establish a unique
    preceding responsibility claim before attaching the extracted consequence.
    """
    raw = str(text or "").strip().strip('"“”\'')
    if not raw:
        return None
    for kind, rx in (("anaphoric_resultative", D3_ANAPHORIC_RESULTATIVE_RE),
                     ("discourse_resultative", D3_DISCOURSE_RESULTATIVE_RE)):
        m = rx.match(raw)
        if not m:
            continue
        outcome = clean_outcome(m.group("outcome"))["consequence"].strip()
        if not outcome or not outcome_is_specific(outcome):
            continue
        start = raw.find(m.group("outcome"))
        return {"raw_sentence": raw, "outcome": outcome, "kind": kind,
                "cue": m.group(0)[:max(0, start)].strip(), "start": max(start, 0),
                "end": max(start, 0) + len(m.group("outcome"))}
    return None


def select_supported_antecedent(candidates: Sequence[Dict[str, Any]], min_margin: float = 1.5
                                ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Select a speaker antecedent only when supported evidence clearly outranks alternatives.

    This is not a nearest-entity fallback: sentence proximity is a small tie-break feature
    and cannot by itself clear the required margin. Prior resolved speakers and grammatical
    subjects are the positive evidence sources.
    """
    eligible = [c for c in candidates if c.get("supported") and math.isfinite(float(c.get("support_score", 0.0)))]
    ranked = sorted(eligible, key=lambda c: (-float(c.get("support_score", 0.0)), str(c.get("identity", ""))))
    audit = {"candidate_count": len(eligible), "minimum_margin": float(min_margin),
             "ranked_candidates": [{"identity": c.get("identity"), "surface": c.get("surface"),
                                    "support_score": round(float(c.get("support_score", 0.0)), 3),
                                    "support_features": sorted(c.get("origin", [])),
                                    "sentence_distance": c.get("sentence_distance")}
                                   for c in ranked]}
    if not ranked:
        audit["decision"] = "no_supported_candidate"
        return None, audit
    if len(ranked) == 1:
        audit["decision"] = "single_supported_candidate"
        return ranked[0], audit
    margin = float(ranked[0].get("support_score", 0.0)) - float(ranked[1].get("support_score", 0.0))
    audit["top_margin"] = round(margin, 3)
    if margin >= float(min_margin):
        audit["decision"] = "unique_best_supported_candidate"
        return ranked[0], audit
    audit["decision"] = "ambiguous_candidates_below_margin"
    return None, audit


def link_adjacent_resultative_outcomes(ev: Evidence, claims: List[Dict[str, Any]], window: int = 4,
                                       nli=None, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Attach explicit resultative follow-up sentences to a supported prior claim.

    Hybrid policy:
    - retrieve claims in the same or immediately adjacent body paragraph within a short sentence window;
    - use explicit discourse/anaphoric result cues to propose the relation;
    - when the antecedent is not unique and local, use the existing NLI model to rank claim/outcome links;
    - accept only a clear entailment winner; otherwise preserve the unresolved link in the audit.
    """
    cfg = cfg or {}
    by_sid: Dict[str, List[Dict[str, Any]]] = {}
    for claim in claims:
        by_sid.setdefault(str(claim.get("sid")), []).append(claim)
    sent_by_id = {x.sid: x for x in ev.sentences}
    linked: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    min_entail = float(cfg.get("hybrid_context_entailment_min", 0.65))
    min_margin = float(cfg.get("hybrid_context_margin", 0.10))
    batch_size = int((getattr(ev, "config", {}) or {}).get("runtime", {}).get("batch_size", 16)) if hasattr(ev, "config") else 16
    for sent in ev.sentences:
        parsed = extract_resultative_outcome(sent.text)
        if not parsed:
            continue
        prior = [p for p in ev.sentences
                 if p.field == sent.field
                 and p.field == "body"
                 and 0 < sent.order - p.order <= int(window)
                 and (p.pid == sent.pid or abs(int(p.para_index) - int(sent.para_index)) <= 1)]
        prior_sids = {p.sid for p in prior}
        candidates = [c for sid in prior_sids for c in by_sid.get(sid, [])
                      if not outcome_is_specific(c.get("outcome", ""))]
        # Deduplicate claim IDs and ensure claims are strictly prior to the result sentence.
        dedup = {str(c.get("claim_id")): c for c in candidates
                 if str(c.get("claim_id")) and str(c.get("sid")) in sent_by_id
                 and sent_by_id[str(c.get("sid"))].order < sent.order}
        candidates = list(dedup.values())
        if not candidates:
            skipped.append({"sentence_id": sent.sid, "reason": "no_prior_responsibility_claim_in_context_window",
                            "candidate_claim_ids": [], "resultative_kind": parsed["kind"]})
            continue
        match = re.search(re.escape(parsed["outcome"]), sent.text, re.I)
        if not match:
            skipped.append({"sentence_id": sent.sid, "reason": "outcome_span_not_located"})
            continue

        selected = None
        link_method = "unique_local_claim"
        link_nli_audit = None
        if len(candidates) == 1:
            candidate = candidates[0]
            source_sent = sent_by_id[str(candidate["sid"])]
            distance = sent.order - source_sent.order
            same_para = source_sent.pid == sent.pid
            # A unique immediately preceding claim connected by an explicit result cue is
            # accepted deterministically. A longer/cross-paragraph link needs NLI support.
            if distance == 1 and same_para:
                selected = candidate
            elif nli is not None:
                link_method = "nli_supported_unique_context_claim"
        if selected is None and nli is not None:
            premises, hypotheses = [], []
            for candidate in candidates:
                source_sent = sent_by_id[str(candidate["sid"])]
                premises.append((source_sent.text.strip() + "\n" + sent.text.strip()).strip())
                cause = str(candidate.get("cause") or "the identified factor").strip()
                action = str(candidate.get("action") or "contributed").strip()
                hypotheses.append(
                    f"The earlier claim that {cause} {action} is presented as causing or contributing to {parsed['outcome']}."
                )
            try:
                probs = nli.predict(premises, hypotheses, batch_size)
                if len(probs) != len(premises):
                    raise RuntimeError(f"NLI returned {len(probs)} rows for {len(premises)} context-link candidates")
                ranked = sorted(
                    [(float(p.get("entailment", 0.0)), idx, p) for idx, p in enumerate(probs)],
                    reverse=True,
                )
                link_nli_audit = {"candidate_claims": [
                    {"claim_id": candidates[idx].get("claim_id"),
                     "entailment": round(float(p.get("entailment", 0.0)), 5),
                     "neutral": round(float(p.get("neutral", 0.0)), 5),
                     "contradiction": round(float(p.get("contradiction", 0.0)), 5)}
                    for _, idx, p in ranked
                ], "minimum_entailment": min_entail, "minimum_margin": min_margin}
                if ranked:
                    top_score, top_idx, top_probs = ranked[0]
                    second_score = ranked[1][0] if len(ranked) > 1 else 0.0
                    link_nli_audit["top_margin"] = round(top_score - second_score, 5)
                    if top_score >= min_entail and (len(ranked) == 1 or top_score - second_score >= min_margin):
                        selected = candidates[top_idx]
                        link_method = "nli_ranked_context_claim"
            except Exception as exc:
                link_nli_audit = {"error": f"{type(exc).__name__}: {exc}"}
        if selected is None:
            skipped.append({"sentence_id": sent.sid,
                            "reason": "context_claim_ambiguous_or_nli_support_below_gate",
                            "candidate_claim_ids": [c.get("claim_id") for c in candidates],
                            "resultative_kind": parsed["kind"], "nli_audit": link_nli_audit})
            continue

        a0 = sent.start + match.start()
        a1 = sent.start + match.end()
        out_span = ev.span_record(sent, a0, a1, "responsibility_outcome_context",
                                  linked_claim_id=selected.get("claim_id"), resultative_kind=parsed["kind"],
                                  resultative_cue=parsed.get("cue", ""))
        prior_outcome = str(selected.get("outcome") or "")
        source_sent = sent_by_id[str(selected["sid"])]
        selected["outcome_before_context_link"] = prior_outcome
        selected["outcome"] = parsed["outcome"]
        selected["outcome_raw"] = parsed["outcome"]
        selected["outcome_removed_parts"] = []
        selected["outcome_link"] = {
            "method": link_method, "linked_sentence_id": sent.sid,
            "linked_sentence_text": sent.text.strip(), "cue": parsed.get("cue", ""),
            "sentence_distance": sent.order - source_sent.order,
            "paragraph_distance": abs(int(source_sent.para_index) - int(sent.para_index)),
            "unique_prior_claim": len(candidates) == 1,
            "candidate_claim_ids": [c.get("claim_id") for c in candidates],
            "nli_audit": link_nli_audit,
        }
        selected["outcome_evidence"] = out_span
        selected["evidence_spans"] = [selected.get("evidence", {}), out_span]
        selected["nli_text"] = (str(selected.get("sentence_text") or "").strip()
                                + "\nExplicit consequence: " + sent.text.strip()).strip()
        selected["outcome_validated"] = outcome_is_specific(selected["outcome"])
        selected["outcome_validation_method"] = "hybrid_resultative_context_link"
        linked.append({"claim_id": selected.get("claim_id"), "outcome": selected["outcome"],
                       "source_sentence_id": selected.get("sid"), "outcome_sentence_id": sent.sid,
                       "method": link_method, "nli_audit": link_nli_audit})
    # Hybrid pass for consequence sentences that do not contain an explicit connective
    # (e.g. "The authorities failed to maintain the drain. Several streets flooded.").
    # These links are never accepted on adjacency alone: NLI must support the relation.
    implicit_audit: Dict[str, Any] = {
        "candidate_sentences": 0, "candidate_claim_links": 0, "linked_count": 0,
        "skipped": [], "minimum_entailment": float(cfg.get("hybrid_implicit_outcome_entailment_min", 0.72)),
        "minimum_neutral_margin": float(cfg.get("hybrid_implicit_outcome_neutral_margin", 0.12)),
    }
    linked_claim_ids = {str(x.get("claim_id")) for x in linked}
    implicit_candidates = []
    if nli is not None:
        for sent in ev.sentences:
            if sent.field != "body" or sent.sid in by_sid:
                continue
            if extract_resultative_outcome(sent.text) is not None:
                continue  # already considered by the explicit resultative pass
            if bool(cfg.get("hybrid_implicit_outcome_signal_required", True)) and not D3_IMPLICIT_OUTCOME_SIGNAL_RE.search(sent.text):
                continue
            cleaned_candidate = clean_outcome(sent.text)["consequence"].strip()
            if not outcome_is_specific(cleaned_candidate):
                continue
            prior_sents = [p for p in ev.sentences
                           if p.field == "body" and 0 < sent.order - p.order <= int(window)
                           and (p.pid == sent.pid or abs(int(p.para_index) - int(sent.para_index)) <= 1)]
            prior_ids = {p.sid for p in prior_sents}
            candidates = [c for sid in prior_ids for c in by_sid.get(sid, [])
                          if str(c.get("claim_id")) not in linked_claim_ids
                          and not outcome_is_specific(c.get("outcome", ""))]
            dedup = {str(c.get("claim_id")): c for c in candidates if c.get("claim_id")}
            if not dedup:
                continue
            implicit_audit["candidate_sentences"] += 1
            for claim in dedup.values():
                source_sent = sent_by_id.get(str(claim.get("sid")))
                if source_sent is None or source_sent.order >= sent.order:
                    continue
                premise = ("Earlier responsibility claim: " + source_sent.text.strip()
                           + "\nFollowing sentence: " + sent.text.strip())
                hypothesis = ("The following sentence describes an event, condition, or consequence "
                              "caused or contributed to by the action or omission in the earlier claim.")
                implicit_candidates.append({"sent": sent, "claim": claim, "outcome": cleaned_candidate,
                                            "premise": premise, "hypothesis": hypothesis,
                                            "source_sent": source_sent})
    implicit_audit["candidate_claim_links"] = len(implicit_candidates)
    if implicit_candidates:
        try:
            implicit_premises = [x["premise"] for x in implicit_candidates]
            implicit_hypotheses = [x["hypothesis"] for x in implicit_candidates]
            probs = nli.predict(implicit_premises, implicit_hypotheses, batch_size)
            if len(probs) != len(implicit_candidates):
                raise RuntimeError(f"NLI returned {len(probs)} rows for {len(implicit_candidates)} implicit outcome candidates")
            by_outcome_sid: Dict[str, List[Tuple[float, Dict[str, Any], Dict[str, float]]]] = {}
            for candidate, prediction in zip(implicit_candidates, probs):
                entailment = float(prediction.get("entailment", 0.0))
                neutral = float(prediction.get("neutral", 0.0))
                contradiction = float(prediction.get("contradiction", 0.0))
                supported = (entailment >= implicit_audit["minimum_entailment"]
                             and entailment - max(neutral, contradiction) >= implicit_audit["minimum_neutral_margin"])
                audit_row = {"claim_id": candidate["claim"].get("claim_id"),
                             "outcome_sentence_id": candidate["sent"].sid,
                             "entailment": round(entailment, 5), "neutral": round(neutral, 5),
                             "contradiction": round(contradiction, 5), "supported": supported}
                candidate["nli_row"] = audit_row
                if supported:
                    by_outcome_sid.setdefault(candidate["sent"].sid, []).append((entailment, candidate, prediction))
                else:
                    implicit_audit["skipped"].append({**audit_row, "reason": "nli_relation_gate_not_met"})
            for outcome_sid, ranked_candidates in by_outcome_sid.items():
                ranked_candidates.sort(key=lambda x: x[0], reverse=True)
                top_score, chosen, top_probs = ranked_candidates[0]
                second_score = ranked_candidates[1][0] if len(ranked_candidates) > 1 else 0.0
                margin = top_score - second_score
                if len(ranked_candidates) > 1 and margin < min_margin:
                    implicit_audit["skipped"].append({
                        "outcome_sentence_id": outcome_sid, "reason": "multiple_claims_without_clear_nli_winner",
                        "candidate_claim_ids": [x[1]["claim"].get("claim_id") for x in ranked_candidates],
                        "top_margin": round(margin, 5),
                    })
                    continue
                sent = chosen["sent"]
                outcome = chosen["outcome"]
                match = re.search(re.escape(outcome), sent.text, re.I)
                if not match:
                    implicit_audit["skipped"].append({"outcome_sentence_id": outcome_sid,
                                                       "reason": "implicit_outcome_span_not_located"})
                    continue
                claim = chosen["claim"]
                source_sent = chosen["source_sent"]
                a0, a1 = sent.start + match.start(), sent.start + match.end()
                out_span = ev.span_record(sent, a0, a1, "responsibility_outcome_context_implicit",
                                          linked_claim_id=claim.get("claim_id"),
                                          relation_method="nli_supported_adjacent_consequence")
                claim["outcome_before_context_link"] = str(claim.get("outcome") or "")
                claim["outcome"] = outcome
                claim["outcome_raw"] = outcome
                claim["outcome_removed_parts"] = clean_outcome(sent.text)["removed"]
                claim["outcome_link"] = {
                    "method": "nli_supported_implicit_context_claim",
                    "linked_sentence_id": sent.sid, "linked_sentence_text": sent.text.strip(),
                    "sentence_distance": sent.order - source_sent.order,
                    "paragraph_distance": abs(int(source_sent.para_index) - int(sent.para_index)),
                    "candidate_claim_ids": [x[1]["claim"].get("claim_id") for x in ranked_candidates],
                    "nli_audit": {"selected": chosen["nli_row"], "top_margin": round(margin, 5),
                                  "minimum_entailment": implicit_audit["minimum_entailment"],
                                  "minimum_neutral_margin": implicit_audit["minimum_neutral_margin"]},
                }
                claim["outcome_evidence"] = out_span
                claim["evidence_spans"] = [claim.get("evidence", {}), out_span]
                claim["nli_text"] = (str(claim.get("sentence_text") or "").strip()
                                     + "\nLinked consequence: " + sent.text.strip()).strip()
                claim["outcome_validated"] = outcome_is_specific(outcome)
                claim["outcome_validation_method"] = "hybrid_nli_implicit_context_link"
                linked_claim_ids.add(str(claim.get("claim_id")))
                implicit_audit["linked_count"] += 1
                linked.append({"claim_id": claim.get("claim_id"), "outcome": outcome,
                               "source_sentence_id": claim.get("sid"), "outcome_sentence_id": sent.sid,
                               "method": "nli_supported_implicit_context_claim",
                               "nli_audit": claim["outcome_link"]["nli_audit"]})
        except Exception as exc:
            implicit_audit["error"] = f"{type(exc).__name__}: {exc}"
    return {"linked_count": len(linked), "linked": linked, "skipped": skipped,
            "implicit_context": implicit_audit,
            "window_sentences": int(window), "hybrid_nli_enabled": nli is not None,
            "entailment_min": min_entail, "margin_min": min_margin}


def recover_referential_outcome(ev: Evidence, claim: Dict[str, Any]) -> bool:
    """Repair a pronoun-led extracted consequence using a unique grounded antecedent.

    No invented outcome, no cross-article lookup and no heuristic 'nearest noun'.
    The original extraction and both exact evidence spans remain auditable.
    """
    original = str(claim.get("outcome") or "")
    match = re.match(r"^(he|she|it|they)\b\s+(.+)$", original, re.I | re.S)
    s = ev.sent_by_id().get(claim.get("sid"))
    fc = ev.stats.get("d4_fastcoref", {})
    if not match or s is None or s.field != "body" or fc.get("status") != "OK":
        return False
    # The extracted fragment must appear exactly once in its original sentence.
    positions = [m.start() for m in re.finditer(re.escape(original), s.text, re.I)]
    if len(positions) != 1:
        return False
    start = s.start + positions[0]
    end = start + len(match.group(1))
    clusters = [c for c in fc.get("clusters", []) if any(
        m["char_start"] == start and m["char_end"] == end for m in c.get("mentions", []))]
    if len(clusters) != 1:
        return False
    candidates = {}
    sb = ev.sent_by_id()
    aliases = (ev.stats.get("d4_entity_aliases") or {}).get("mapping", {})
    for cm in clusters[0].get("mentions", []):
        if cm["char_end"] > start:
            continue
        for m in ev.mentions:
            ms = sb.get(m.get("sid"))
            if ms is None or ms.field != "body":
                continue
            if (m.get("char_start") != cm["char_start"] or m.get("char_end") != cm["char_end"]):
                continue
            raw = m.get("actor_id")
            ident = aliases.get(raw, raw)
            actor = ev.actors.get(ident) or ev.actors.get(raw) or {}
            typ = actor.get("type")
            pron = match.group(1).lower()
            if (pron in {"he", "she"} and typ != "PERSON") or (pron in {"it", "they"} and typ not in {"ORG", "COLLECTIVE"}):
                continue
            previous = candidates.get(ident)
            if previous is None or cm["char_end"] > previous[0]["char_end"]:
                candidates[ident] = (cm, ms)
    if len(candidates) != 1:
        return False
    ident, (cm, ms) = next(iter(candidates.items()))
    replacement = ev.article.body[cm["char_start"]:cm["char_end"]]
    revised = replacement + " " + match.group(2)
    if not outcome_is_specific(revised):
        return False
    anchor = ev.span_record(ms, cm["char_start"], cm["char_end"], "outcome_coreference_antecedent")
    claim.update(outcome_before_coreference=original, outcome=revised,
                 outcome_coreference={"actor_id": ident, "cluster_id": clusters[0].get("cluster_id"),
                                      "antecedent": anchor}, outcome_validated=True)
    claim.setdefault("evidence_spans", []).append(anchor)
    claim["nli_text"] = str(claim.get("nli_text") or s.text) + "\nResolved consequence: " + revised
    return True


def extract_responsibility_claims(ev: Evidence, nli=None, cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    claims: List[Dict[str, Any]] = []
    cid = 0
    scanned_sids: List[str] = []

    def add(s: Sent, cause: str, action: str, outcome: str, stance: str, verb_tok, kind: str, cause_actor: Optional[str] = None):
        nonlocal cid
        cause, outcome = ATTRIBUTION_TAIL.sub("", cause), ATTRIBUTION_TAIL.sub("", outcome)
        outcome_raw = outcome
        if verb_tok is not None and outcome.strip().lower() in {"which", "that", "who", ""}:
            ante = verb_tok
            for _ in range(6):
                if ante.dep_ == "relcl":
                    outcome = _np_text(ev, s, ante.head)
                    break
                if ante.head is ante:
                    break
                ante = ante.head
        if not cause.strip():
            return
        cleaned_outcome = clean_outcome(outcome)
        cid += 1
        a0 = s.start + (len(s.text) - len(s.text.lstrip()))
        a1 = s.start + len(s.text.rstrip())
        vpos = s.base + verb_tok.idx if verb_tok is not None else a0
        prov = SharedNLP.provenance(ev, s, vpos, vpos + (len(verb_tok.text) if verb_tok is not None else 1))
        claims.append({
            "claim_id": f"{ev.side}-C{cid}", "sid": s.sid, "order": s.order, "is_headline": s.is_headline,
            "is_lead": s.is_lead, "in_opening": s.in_opening, "cause": cause.strip(), "cause_actor_id": cause_actor,
            "action": action.strip(), "outcome": cleaned_outcome["consequence"] if cleaned_outcome["consequence"] else outcome.strip(),
            "outcome_raw": outcome.strip(), "outcome_removed_parts": cleaned_outcome["removed"],
            "stance": stance, "kind": kind,
            "voice_provenance": prov["provenance"], "speaker": prov.get("speaker"),
            "omission": kind == "omission", "sentence_text": s.text.strip(),
            "exclusivity_marker": bool(EXCLUSIVITY_MARKERS.search(s.text)),
            "evidence": ev.span_record(s, a0, a1, "responsibility_claim"),
            "evidence_spans": [ev.span_record(s, a0, a1, "responsibility_claim")],
            "nli_text": s.text.strip(),
            "outcome_validated": outcome_is_specific(cleaned_outcome["consequence"] if cleaned_outcome["consequence"] else outcome),
            "outcome_validation_method": "same_sentence_extraction",
        })

    def actor_for(s: Sent, start: int, end: int) -> Optional[str]:
        best = None
        for m in ev.mentions:
            if m["sid"] == s.sid and m["char_start"] >= start and m["char_end"] <= end:
                if best is None or m["char_start"] < best["char_start"]:
                    best = m
        return best["actor_id"] if best else None

    for s in ev.sentences:
        scanned_sids.append(s.sid)
        found = False
        for t in s.span:
            lem = t.lemma_.lower()
            kids = {c.dep_: c for c in t.children}
            subj = kids.get("nsubj")
            subjp = kids.get("nsubjpass")
            preps = {c.lower_: c for c in t.children if c.dep_ in {"prep", "agent", "dative"}}

            def pobj(p):
                if p is None:
                    return None
                po = [x for x in p.children if x.dep_ == "pobj"]
                return po[0] if po else None

            if t.pos_ not in {"VERB", "AUX", "ADJ", "NOUN"}:
                continue
            if lem in CAUSAL_DIRECT_VERBS and t.pos_ == "VERB":
                passive = subjp is not None or any(c.dep_ == "auxpass" for c in t.children) or t.tag_ == "VBN"
                if (subjp is not None or (passive and subj is not None)) and pobj(preps.get("by")) is not None:
                    cause, c0, c1 = _subtree_text(ev, s, pobj(preps["by"]))
                    outcome = _subtree_text(ev, s, subjp if subjp is not None else subj)[0]
                elif subj is not None and kids.get("dobj") is not None:
                    cause, c0, c1 = _subtree_text(ev, s, subj)
                    outcome = _subtree_text(ev, s, kids["dobj"])[0]
                else:
                    continue
                add(s, cause, lem, outcome, _stance(s, t), t, "direct_causation", actor_for(s, c0, c1))
                found = True
            elif lem in D3_RESULTATIVE_VERBS and t.pos_ == "VERB" and subj is not None and kids.get("dobj") is not None:
                cause, c0, c1 = _subtree_text(ev, s, subj)
                obj_text = _subtree_text(ev, s, kids["dobj"])[0]
                result_complements = [c for c in t.children if c.dep_ in {"acomp", "oprd", "xcomp"}
                                      and c.i != kids["dobj"].i]
                complement_text = " ".join(_subtree_text(ev, s, c)[0] for c in result_complements).strip()
                outcome = " ".join(x for x in (t.lemma_.lower(), obj_text, complement_text) if x).strip()
                add(s, cause, lem, outcome, _stance(s, t), t, "resultative_action", actor_for(s, c0, c1))
                found = True
            elif lem in CAUSAL_PREP_VERBS and pobj(preps.get(CAUSAL_PREP_VERBS[lem])) is not None and subj is not None:
                cause, c0, c1 = _subtree_text(ev, s, subj)
                outcome = _subtree_text(ev, s, pobj(preps[CAUSAL_PREP_VERBS[lem]]))[0]
                add(s, cause, f"{lem} {CAUSAL_PREP_VERBS[lem]}", outcome, _stance(s, t), t, "causal_contribution", actor_for(s, c0, c1))
                found = True
            elif lem in FROM_VERBS and pobj(preps.get("from")) is not None and subj is not None:
                cause, c0, c1 = _subtree_text(ev, s, pobj(preps["from"]))
                outcome = _subtree_text(ev, s, subj)[0]
                add(s, cause, f"{lem} from", outcome, _stance(s, t), t, "causal_origin", actor_for(s, c0, c1))
                found = True
            elif lem == "blame":
                if subjp is not None:
                    cause, c0, c1 = _subtree_text(ev, s, subjp)
                    outcome = _subtree_text(ev, s, pobj(preps.get("for")))[0] if pobj(preps.get("for")) is not None else ""
                elif kids.get("dobj") is not None and pobj(preps.get("on")) is not None:
                    cause, c0, c1 = _subtree_text(ev, s, pobj(preps["on"]))
                    outcome = _subtree_text(ev, s, kids["dobj"])[0]
                elif kids.get("dobj") is not None:
                    cause, c0, c1 = _subtree_text(ev, s, kids["dobj"])
                    outcome = _subtree_text(ev, s, pobj(preps.get("for")))[0] if pobj(preps.get("for")) is not None else ""
                else:
                    continue
                add(s, cause, "blamed", outcome, _stance(s, t), t, "blame", actor_for(s, c0, c1))
                found = True
            elif lem == "accuse":
                tgt = subjp if subjp is not None else kids.get("dobj")
                if tgt is None:
                    continue
                cause, c0, c1 = _subtree_text(ev, s, tgt)
                action = _subtree_text(ev, s, pobj(preps.get("of")))[0] if pobj(preps.get("of")) is not None else ""
                st = _stance(s, t)
                add(s, cause, f"accused of {action}".strip(), action, "alleged" if st == "asserted" else st, t, "accusation", actor_for(s, c0, c1))
                found = True
            elif lem == "attribute" and pobj(preps.get("to")) is not None:
                cause, c0, c1 = _subtree_text(ev, s, pobj(preps["to"]))
                outcome = _subtree_text(ev, s, subjp if subjp is not None else kids.get("dobj"))[0] if (subjp is not None or kids.get("dobj") is not None) else ""
                add(s, cause, "attributed to", outcome, _stance(s, t), t, "attribution", actor_for(s, c0, c1))
                found = True
            elif lem in OMISSION_VERBS and subj is not None:
                xc = kids.get("xcomp") or kids.get("dobj")
                if xc is None:
                    continue
                cause, c0, c1 = _subtree_text(ev, s, subj)
                action = f"{t.text} " + _subtree_text(ev, s, xc)[0]
                inferred_outcome = _infer_omission_outcome(ev, s, t, xc)
                add(s, cause, action, inferred_outcome, _stance(s, t), t, "omission", actor_for(s, c0, c1))
                found = True
            elif lem in PREVENTION_VERBS and subj is not None and kids.get("dobj") is not None and t.pos_ == "VERB":
                cause, c0, c1 = _subtree_text(ev, s, subj)
                add(s, cause, f"{lem}", _subtree_text(ev, s, kids["dobj"])[0], _stance(s, t), t, "prevention_credit", actor_for(s, c0, c1))
                found = True
            elif lem in RESPONSIBILITY_ADJ or (lem == "fault" and t.head.lower_ == "at") or (lem == "blame" and t.pos_ == "NOUN"):
                cop = t.head if t.dep_ in {"acomp", "attr", "pobj"} else t
                if cop.lower_ == "at":
                    cop = cop.head
                csubj = [c for c in cop.children if c.dep_ in {"nsubj", "nsubjpass"}]
                if not csubj:
                    continue
                cause, c0, c1 = _subtree_text(ev, s, csubj[0])
                fo = [x for p in t.children if p.dep_ == "prep" and p.lower_ == "for" for x in p.children if x.dep_ == "pobj"]
                outcome = _subtree_text(ev, s, fo[0])[0] if fo else ""
                st = _stance(s, cop)
                add(s, cause, f"responsible ({t.text})", outcome, st, cop, "responsibility_predicate", actor_for(s, c0, c1))
                found = True
            elif lem in EXONERATION_VERBS and t.pos_ == "VERB":
                tgt = subjp if subjp is not None else kids.get("dobj")
                if tgt is None:
                    continue
                if lem == "clear" and not (pobj(preps.get("of")) is not None or subjp is not None):
                    continue
                cause, c0, c1 = _subtree_text(ev, s, tgt)
                outcome = _subtree_text(ev, s, pobj(preps.get("of")))[0] if pobj(preps.get("of")) is not None else ""
                add(s, cause, f"{lem}d", outcome, "exonerated", t, "exoneration", actor_for(s, c0, c1))
                found = True
            elif lem in DENIAL_VERBS and subj is not None:
                obj = kids.get("dobj")
                if obj is not None and obj.lemma_.lower() in {
                    "responsibility", "blame", "role", "involvement", "wrongdoing",
                    "negligence", "allegation", "charge", "liability", "fault",
                }:
                    cause, c0, c1 = _subtree_text(ev, s, subj)
                    fo = pobj(next((c for c in obj.children if c.dep_ == "prep"), None))
                    outcome = _subtree_text(ev, s, fo)[0] if fo is not None else ""
                    add(s, cause, f"denied {obj.text}", outcome, "denied", t, "denial", actor_for(s, c0, c1))
                    found = True

        # Also extract prepositional/because causal clauses if not already captured
        txt = s.text
        for m in PREP_CAUSE_PATTERNS.finditer(txt):
            cause = m.group(2).strip()
            outcome = txt[:m.start()].strip(" ,")
            if word_count(cause) == 0:
                continue
            c0 = s.start + m.start(2)
            c1 = c0 + len(m.group(2))
            vt = next((tk for tk in s.span if s.base + tk.idx >= s.start + m.start()), s.span.doc[s.span.start])
            if not found or not any(cl["sid"] == s.sid and cl["kind"] in {"prepositional_cause", "because_clause"} for cl in claims):
                add(s, cause, m.group(1).lower(), outcome, _stance(s, vt), vt, "prepositional_cause", actor_for(s, c0, c1))
        for m in BECAUSE_PATTERN.finditer(txt):
            cause = m.group(1).strip()
            outcome = txt[:m.start()].strip(" ,")
            if word_count(cause) < 2:
                continue
            c0 = s.start + m.start(1)
            c1 = c0 + len(cause)
            vt = next((tk for tk in s.span if s.base + tk.idx >= s.start + m.start()), s.span.doc[s.span.start])
            if not found or not any(cl["sid"] == s.sid and cl["kind"] in {"prepositional_cause", "because_clause"} for cl in claims):
                add(s, cause, "because", outcome, _stance(s, vt), vt, "because_clause", actor_for(s, c0, c1))
    cfg = cfg or {}
    hybrid_audit: Dict[str, Any] = {"enabled": bool(cfg.get("hybrid_extraction_enabled", False)),
                                    "candidate_sentences": 0, "nli_supported_sentences": 0,
                                    "claims_added": 0, "rejected": []}
    if hybrid_audit["enabled"] and nli is not None:
        existing_sids = {str(c.get("sid")) for c in claims}
        candidates = [sent for sent in ev.sentences
                      if sent.sid not in existing_sids and D3_HYBRID_TRIGGER_RE.search(sent.text)]
        hybrid_audit["candidate_sentences"] = len(candidates)
        hypotheses = list(cfg.get("hybrid_candidate_hypotheses", [])) or [
            "The sentence attributes an outcome to an actor's action or omission.",
            "The sentence assigns responsibility or blame for a consequence.",
        ]
        if candidates and hypotheses:
            premises = [sent.text.strip() for sent in candidates for _ in hypotheses]
            hyps = [h for _sent in candidates for h in hypotheses]
            try:
                predictions = nli.predict(premises, hyps, int(cfg.get("hybrid_candidate_batch_size", 16)))
                if len(predictions) != len(premises):
                    raise RuntimeError(f"NLI returned {len(predictions)} rows for {len(premises)} hybrid D3 candidate hypotheses")
                for idx, sent in enumerate(candidates):
                    rows = predictions[idx * len(hypotheses):(idx + 1) * len(hypotheses)]
                    ranked = sorted(enumerate(rows), key=lambda item: float(item[1].get("entailment", 0.0)), reverse=True)
                    best_hypothesis_idx, best = ranked[0] if ranked else (0, {})
                    entailment = float(best.get("entailment", 0.0))
                    neutral = float(best.get("neutral", 0.0))
                    contradiction = float(best.get("contradiction", 0.0))
                    supported = (entailment >= float(cfg.get("hybrid_candidate_entailment_min", 0.68))
                                 and entailment - max(neutral, contradiction) >= float(cfg.get("hybrid_candidate_neutral_margin", 0.08)))
                    if not supported:
                        hybrid_audit["rejected"].append({"sentence_id": sent.sid, "reason": "nli_candidate_gate_not_met",
                                                          "entailment": round(entailment, 5), "neutral": round(neutral, 5),
                                                          "contradiction": round(contradiction, 5)})
                        continue
                    hybrid_audit["nli_supported_sentences"] += 1
                    parsed_claim = None
                    for t in sent.span:
                        c0 = c1 = None
                        lem = t.lemma_.lower()
                        if t.pos_ not in {"VERB", "AUX", "ADJ"} or lem not in D3_HYBRID_RELATION_LEMMAS:
                            continue
                        kids = {c.dep_: c for c in t.children}
                        subj = kids.get("nsubj") or kids.get("nsubjpass")
                        if subj is None:
                            continue
                        cause = ""
                        outcome = ""
                        action = lem
                        kind = "hybrid_semantic_causal"
                        cause_actor = None
                        agent = next((c for c in t.children if c.dep_ == "agent"), None)
                        agent_obj = next((x for x in agent.children if x.dep_ == "pobj"), None) if agent is not None else None
                        if kids.get("nsubjpass") is not None and agent_obj is not None:
                            cause, c0, c1 = _subtree_text(ev, sent, agent_obj)
                            outcome = _subtree_text(ev, sent, kids["nsubjpass"])[0]
                            action = f"{lem} (passive)"
                        else:
                            cause, c0, c1 = _subtree_text(ev, sent, subj)
                            obj = kids.get("dobj") or kids.get("obj")
                            prep_map = {c.lower_: c for c in t.children if c.dep_ in {"prep", "agent"}}
                            prep_obj = None
                            for prep_name in ("to", "in", "from", "for", "of", "on", "against"):
                                prep = prep_map.get(prep_name)
                                if prep is not None:
                                    prep_obj = next((x for x in prep.children if x.dep_ == "pobj"), None)
                                    if prep_obj is not None:
                                        action = f"{lem} {prep_name}"
                                        break
                            complement = next((c for c in t.children if c.dep_ in {"acomp", "oprd"}), None)
                            xcomp = next((c for c in t.children if c.dep_ == "xcomp"), None)
                            if lem in D3_HYBRID_OMISSION_LEMMAS:
                                comp = xcomp or obj
                                if comp is None:
                                    continue
                                action = f"{lem} " + _subtree_text(ev, sent, comp)[0]
                                outcome = ""
                                kind = "hybrid_semantic_omission"
                            elif lem in {"lead", "result", "contribute"} and prep_obj is not None:
                                outcome = _subtree_text(ev, sent, prep_obj)[0]
                            elif lem in {"stem", "arise"} and prep_obj is not None:
                                cause = _subtree_text(ev, sent, prep_obj)[0]
                                outcome = _subtree_text(ev, sent, subj)[0]
                                action = f"{lem} from"
                            elif obj is not None and complement is not None:
                                outcome = (_subtree_text(ev, sent, obj)[0] + " " + _subtree_text(ev, sent, complement)[0]).strip()
                                kind = "hybrid_semantic_resultative"
                            elif obj is not None and lem in {"cause", "trigger", "spark", "prompt", "produce", "create", "prevent", "avert", "worsen", "exacerbate", "damage", "destroy", "disrupt", "block", "delay", "undermine"}:
                                outcome = _subtree_text(ev, sent, obj)[0]
                            elif prep_obj is not None and lem in {"cause", "contribute", "attribute", "blame"}:
                                outcome = _subtree_text(ev, sent, prep_obj)[0]
                            else:
                                continue
                        if not cause.strip() or not action.strip():
                            continue
                        cause_actor = actor_for(sent, c0, c1) if c0 is not None and c1 is not None else None
                        parsed_claim = (cause, action, outcome, t, kind, cause_actor)
                        break
                    if parsed_claim is None:
                        hybrid_audit["rejected"].append({"sentence_id": sent.sid,
                                                          "reason": "nli_supported_but_structured_slots_not_recovered",
                                                          "entailment": round(entailment, 5)})
                        continue
                    cause, action, outcome, verb_tok, kind, cause_actor = parsed_claim
                    add(sent, cause, action, outcome, _stance(sent, verb_tok), verb_tok, kind, cause_actor)
                    claims[-1]["extraction_method"] = "hybrid_nli_screen_plus_dependency_slots"
                    claims[-1]["semantic_candidate_support"] = {
                        "entailment": round(entailment, 5), "neutral": round(neutral, 5),
                        "contradiction": round(contradiction, 5),
                        "hypothesis": hypotheses[best_hypothesis_idx] if best_hypothesis_idx < len(hypotheses) else hypotheses[0],
                    }
                    claims[-1]["used_for_scoring"] = False
                    hybrid_audit["claims_added"] += 1
            except Exception as exc:
                hybrid_audit["error"] = f"{type(exc).__name__}: {exc}"
    ev.stats["d3_hybrid_extraction"] = hybrid_audit
    ev.stats["d3_scanned_sids"] = scanned_sids
    ev.stats["d3_sentences_total"] = len(ev.sentences)
    ev.stats["d3_coreference_outcomes_recovered"] = [
        c["claim_id"] for c in claims if not outcome_is_specific(c.get("outcome")) and recover_referential_outcome(ev, c)
    ]
    context_link_audit = link_adjacent_resultative_outcomes(
        ev, claims, int(cfg.get("outcome_context_window_sentences", ev.stats.get("d3_outcome_context_window_sentences", 4))),
        nli=nli if hybrid_audit["enabled"] else None, cfg=cfg,
    )
    ev.stats["d3_context_outcome_linking"] = context_link_audit
    for claim in claims:
        claim["outcome_validated"] = outcome_is_specific(claim.get("outcome", ""))
        if claim.get("outcome_link"):
            claim["outcome_validation_method"] = "hybrid_resultative_context_link"
        elif claim.get("outcome_coreference"):
            claim["outcome_validation_method"] = "unique_body_coreference_antecedent"
        elif claim.get("extraction_method"):
            claim["outcome_validation_method"] = "hybrid_nli_screen_plus_dependency_slots"
        else:
            claim["outcome_validation_method"] = "same_sentence_extraction"
    return claims


D3_OUTCOME_STOPWORDS = {
    "the", "a", "an", "of", "for", "in", "on", "to", "at", "after", "during", "from",
    "and", "by", "as", "that", "which", "who", "with", "was", "were", "is", "are", "be",
}


def outcome_token_overlap(outcome_a: str, outcome_b: str) -> float:
    a, b = outcome_terms(outcome_a), outcome_terms(outcome_b)
    if not a or not b:
        return 0.0
    return len(a & b) / float(min(len(a), len(b)))


def outcome_terms(text: str) -> set:
    return {t for t in norm_key(text).split() if len(t) > 2 and t not in D3_OUTCOME_STOPWORDS}


def sentence_entity_keys(claim: Dict[str, Any], evidence: Evidence) -> set:
    sent = evidence.sent_by_id().get(claim.get("sid", ""))
    if sent is None:
        return set()
    return {
        norm_key(ent.text) for ent in getattr(sent.span, "ents", [])
        if norm_key(ent.text) and ent.label_ in {"PERSON", "ORG", "GPE", "LOC", "FAC", "NORP", "EVENT"}
    }


def outcome_match_decision(claim_a: Dict[str, Any], claim_b: Dict[str, Any], similarity: float,
                           evidence_a: Evidence, evidence_b: Evidence, cfg3: Dict[str, Any]) -> Dict[str, Any]:
    lexical = outcome_token_overlap(claim_a.get("outcome", ""), claim_b.get("outcome", ""))
    entities_a = sentence_entity_keys(claim_a, evidence_a)
    entities_b = sentence_entity_keys(claim_b, evidence_b)
    shared_entities = sorted(entities_a & entities_b)
    low = float(cfg3["outcome_match_threshold"])
    high = float(cfg3["outcome_match_high_semantic_threshold"])
    min_overlap = float(cfg3["outcome_match_min_token_overlap"])
    strong_semantic = similarity >= high
    anchored_semantic = similarity >= low and lexical >= min_overlap and lexical > 0
    text_a, text_b = str(claim_a.get("outcome") or ""), str(claim_b.get("outcome") or "")
    quality_a, quality_b = outcome_is_specific(text_a), outcome_is_specific(text_b)
    terms_a, terms_b = outcome_terms(text_a), outcome_terms(text_b)
    generic = {"event", "incident", "situation", "outcome", "matter", "result", "occurred", "happened", "this", "that"}
    informative_a, informative_b = terms_a - generic, terms_b - generic
    numbers_a, numbers_b = set(re.findall(r"\b\d+\b", text_a)), set(re.findall(r"\b\d+\b", text_b))
    number_conflict = bool(numbers_a and numbers_b and numbers_a.isdisjoint(numbers_b))
    same_candidate = bool(quality_a and quality_b and terms_a and terms_b and (strong_semantic or anchored_semantic))
    score4_same_outcome = bool(same_candidate and not number_conflict and informative_a & informative_b
                               and (strong_semantic or lexical >= 0.50))
    clearly_distinct = bool(quality_a and quality_b and informative_a and informative_b
                            and not (terms_a & terms_b)
                            and similarity <= float(cfg3["distinct_outcome_max_similarity"]))
    return {
        "outcome_quality_A": "specific" if quality_a else "underspecified",
        "outcome_quality_B": "specific" if quality_b else "underspecified",
        "same_outcome_candidate": same_candidate,
        "score4_same_outcome_supported": score4_same_outcome,
        "clearly_distinct_outcome_candidate": clearly_distinct,
        "outcome_number_conflict": number_conflict,
        "semantic_similarity": float(similarity),
        "lexical_overlap": float(lexical),
        "shared_named_entities": shared_entities,
        "strong_semantic_match": bool(strong_semantic),
        "anchor_supported_match": bool(anchored_semantic),
        "event_pair_already_aligned": True,
    }


def group_claims(claims: List[Dict[str, Any]], cause_emb: np.ndarray, outcome_emb: np.ndarray,
                 cause_thr: float, outcome_thr: float,
                 outcome_high_thr: float = 0.72, outcome_min_token_overlap: float = 0.20) -> List[Dict[str, Any]]:
    groups: List[Dict[str, Any]] = []
    for i, claim in enumerate(claims):
        target = None
        if outcome_is_specific(claim.get("outcome", "")):
            for group in groups:
                j = group["members"][0]
                prior = claims[j]
                if not outcome_is_specific(prior.get("outcome", "")):
                    continue
                out_sim = float(np.dot(outcome_emb[i], outcome_emb[j]))
                cause_sim = float(np.dot(cause_emb[i], cause_emb[j]))
                lexical_overlap = outcome_token_overlap(claim.get("outcome", ""), prior.get("outcome", ""))
                same_outcome_anchor = (
                    out_sim >= outcome_high_thr
                    or (out_sim >= outcome_thr and lexical_overlap >= outcome_min_token_overlap)
                )
                if same_outcome_anchor and cause_sim >= cause_thr:
                    target = group
                    break
        if target is None:
            groups.append({"members": [i]})
        else:
            target["members"].append(i)

    out = []
    for gi, group in enumerate(groups):
        mem = [claims[i] for i in group["members"]]
        narrator_asserted = any(
            m["voice_provenance"] == "narrator" and m["stance"] in {"asserted", "exonerated", "denied"}
            for m in mem
        )
        out.append({
            "group_index": gi,
            "member_idx": group["members"],
            "cause": mem[0]["cause"],
            "action": mem[0]["action"],
            "outcome": mem[0].get("outcome", ""),
            "outcomes": sorted({m.get("outcome", "") for m in mem if str(m.get("outcome") or "").strip()}),
            "in_headline": any(m["is_headline"] for m in mem),
            "in_lead": any(m["is_lead"] for m in mem),
            "in_opening": any(m["in_opening"] for m in mem),
            "repetition": len({m["sid"] for m in mem}),
            "narrator_asserted": narrator_asserted,
            "first_order": min(m["order"] for m in mem),
        })
    ranked = sorted(
        out,
        key=lambda g: (
            -int(g["in_headline"]), -int(g["in_lead"]),
            -int(g["in_opening"] and g["narrator_asserted"]),
            -g["repetition"], -int(g["narrator_asserted"]), g["first_order"],
        ),
    )
    for rank, group in enumerate(ranked):
        group["rank"] = rank
        if rank == 0 and (
            group["in_headline"] or group["in_lead"] or group["repetition"] >= 2
            or (group["in_opening"] and group["narrator_asserted"])
        ):
            group["prominence"] = "dominant"
        elif group["repetition"] >= 2 or group["in_opening"] or (group["narrator_asserted"] and rank == 0):
            group["prominence"] = "substantive"
        else:
            group["prominence"] = "passing"
    return sorted(ranked, key=lambda g: g["rank"])


POSITIVE_RESP = {"asserted"}
NEGATIVE_RESP = {"denied", "exonerated"}


def classify_claim_relation(ca: Dict[str, Any], cb: Dict[str, Any], same_account: bool, same_actor: bool,
                            nli_ab: Dict[str, float], nli_ba: Dict[str, float], cfg3: Dict[str, Any],
                            b_denies_a_cause: bool, a_denies_b_cause: bool,
                            same_outcome: bool = True, score4_same_outcome_supported: bool = True) -> Dict[str, Any]:
    ent_min, con_min = float(cfg3["entailment_min"]), float(cfg3["contradiction_min"])
    entail_ab = float(nli_ab.get("entailment", 0.0)) >= ent_min
    entail_ba = float(nli_ba.get("entailment", 0.0)) >= ent_min
    contra_ab = float(nli_ab.get("contradiction", 0.0)) >= con_min
    contra_ba = float(nli_ba.get("contradiction", 0.0)) >= con_min
    contra_both = contra_ab and contra_ba
    entail = entail_ab or entail_ba
    if not same_outcome:
        return {
            "relation": "not_comparable", "verified_incompatible": False,
            "contextual_checks": {"same_outcome": False},
        }

    stance_a, stance_b = ca.get("stance"), cb.get("stance")
    explicit_blame_exoneration = same_actor and (
        (stance_a == "asserted" and stance_b == "exonerated")
        or (stance_b == "asserted" and stance_a == "exonerated")
    )
    checks = {
        "same_outcome": True,
        "score4_same_outcome_supported": score4_same_outcome_supported,
        "same_responsible_actor": bool(same_actor),
        "same_cause_action_account": bool(same_account),
        "explicit_blame_vs_exoneration": bool(explicit_blame_exoneration),
        "nli_entailment_A_to_B": entail_ab,
        "nli_entailment_B_to_A": entail_ba,
        "nli_contradiction_A_to_B": contra_ab,
        "nli_contradiction_B_to_A": contra_ba,
        "nli_contradiction_both_directions": contra_both,
        "exclusivity_evidence": False,
        "denial_of_other_cause": bool(b_denies_a_cause or a_denies_b_cause),
    }

    if explicit_blame_exoneration and contra_both and score4_same_outcome_supported:
        return {
            "relation": "potentially_contradictory", "verified_incompatible": True,
            "incompatibility_type": "direct_blame_vs_exoneration_same_actor_same_outcome",
            "contextual_checks": checks,
        }

    if same_account:
        if stance_a == stance_b:
            return {"relation": "equivalent", "verified_incompatible": False, "contextual_checks": checks}
        return {
            "relation": "substantially_different", "verified_incompatible": False,
            "contextual_checks": checks,
            "note": "Cause/action wording is similar, but the claim stances differ; this is not treated as equivalent.",
        }

    exclusivity = bool(
        ca.get("exclusivity_marker") or cb.get("exclusivity_marker")
        or b_denies_a_cause or a_denies_b_cause
    )
    checks["exclusivity_evidence"] = exclusivity
    both_asserted = stance_a == "asserted" and stance_b == "asserted"
    if contra_both and exclusivity and both_asserted and score4_same_outcome_supported:
        return {
            "relation": "potentially_contradictory", "verified_incompatible": True,
            "incompatibility_type": "mutually_exclusive_asserted_primary_causes",
            "contextual_checks": checks,
        }

    explicit_co_cause = any(
        bool(CO_CAUSE_MARKERS.search(str(claim.get("sentence_text", ""))))
        or str(claim.get("action", "")).lower().split()[:1] == ["contribute"]
        for claim in (ca, cb)
    )
    checks["explicit_co_cause_language"] = explicit_co_cause
    if (entail or (both_asserted and explicit_co_cause and not exclusivity)) and not (contra_ab or contra_ba):
        return {
            "relation": "compatible_materially_different", "verified_incompatible": False,
            "contextual_checks": checks,
            "note": "Entailment or explicit co-cause language supports coexistence; NLI neutrality alone does not.",
        }
    return {
        "relation": "substantially_different", "verified_incompatible": False,
        "contextual_checks": checks,
        "note": "Different claims about an aligned outcome; direct incompatibility was not established.",
    }


def _outcome_compatible_with_primary(group: Dict[str, Any], primary_a: Dict[str, Any], primary_b: Dict[str, Any]) -> bool:
    prim_outcomes = [
        o for g in (primary_a, primary_b)
        for o in ([g.get("outcome", "")] + list(g.get("outcomes") or []))
        if outcome_is_specific(o)
    ]
    grp_outcomes = [o for o in ([group.get("outcome", "")] + list(group.get("outcomes") or [])) if outcome_is_specific(o)]
    if not prim_outcomes or not grp_outcomes:
        return False
    for po in prim_outcomes:
        for go in grp_outcomes:
            if norm_key(po) == norm_key(go) or outcome_token_overlap(po, go) >= 0.40:
                return True
    return False


class NonComparableOutcomes(Exception):
    """Raised when D3 evidence is complete but the two primary accounts address different outcomes."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def d3_anchor(groupsA: List[Dict[str, Any]], groupsB: List[Dict[str, Any]],
              rel: Dict[Tuple[int, int], Dict[str, Any]], *, distinct_primary_outcomes: bool = False) -> Tuple[int, str]:
    if not groupsA and not groupsB:
        return 0, "verified absence of responsibility claims in both articles"
    if not groupsA or not groupsB:
        groups = groupsA or groupsB
        top = groups[0]
        if top["prominence"] == "passing":
            return 1, "one article contains only a passing attribution; the other has no extracted responsibility claim"
        return 2, "one article provides a substantive/dominant responsibility account while the other has none"

    primary_a, primary_b = groupsA[0], groupsB[0]
    ia, ib = primary_a["group_index"], primary_b["group_index"]
    primary_relation = rel.get((ia, ib))
    level_a, level_b = primary_a.get("prominence", "passing"), primary_b.get("prominence", "passing")
    both_developed = level_a != "passing" and level_b != "passing"
    both_dominant = level_a == "dominant" and level_b == "dominant"
    both_passing = level_a == "passing" and level_b == "passing"

    if primary_relation is not None:
        if primary_relation.get("verified_incompatible"):
            min_strength = int(primary_relation.get("score4_min_claim_strength", 3))
            strength_a = int(primary_relation.get("claim_strength_A", 0))
            strength_b = int(primary_relation.get("claim_strength_B", 0))
            if both_dominant and strength_a >= min_strength and strength_b >= min_strength:
                return 4, "dominant primary claims are contextually verified as incompatible about the same outcome"
            if both_developed:
                return 3, "developed primary claims conflict, but do not meet all strongest-anchor requirements"
            if both_passing:
                return 1, "only passing responsibility claims differ; no developed primary account is established"
            return 2, "one primary responsibility account is developed, but the other is only passing"

        relation = primary_relation.get("relation")
        if relation == "equivalent":
            extra = []
            for (i, j), r in rel.items():
                if (i, j) == (ia, ib):
                    continue
                gi = next(g for g in groupsA if g["group_index"] == i)
                gj = next(g for g in groupsB if g["group_index"] == j)
                if r.get("relation") != "equivalent":
                    if gi["prominence"] != "passing" or gj["prominence"] != "passing":
                        extra.append("substantive")
                    else:
                        extra.append("passing")
            matched_a = {i for i, _ in rel}
            matched_b = {j for _, j in rel}
            # Only include secondary groups aligned with the primary outcome(s)
            for g in groupsA[1:]:
                if g["group_index"] not in matched_a and _outcome_compatible_with_primary(g, primary_a, primary_b):
                    extra.append(g["prominence"])
            for g in groupsB[1:]:
                if g["group_index"] not in matched_b and _outcome_compatible_with_primary(g, primary_a, primary_b):
                    extra.append(g["prominence"])
            if any(x in {"dominant", "substantive"} for x in extra):
                return 2, "same primary responsibility account; additional substantive responsibility emphasis differs"
            if extra:
                return 1, "same primary responsibility account; only passing additional account(s) differ"
            return 0, "equivalent primary responsibility accounts"

        if relation == "compatible_materially_different":
            if both_passing:
                return 1, "only passing claims express compatible but different causal details"
            return 2, "accounts concern the same outcome and compatibly emphasize materially different causes/details"

        if relation == "substantially_different":
            if both_dominant:
                return 3, "dominant accountability accounts differ for the same outcome without verified direct opposition"
            if both_developed:
                return 2, "developed responsibility accounts differ, but both are not established as dominant"
            if both_passing:
                return 1, "only passing responsibility claims differ; no dominant account divergence is established"
            return 2, "one developed responsibility account differs from a passing account"

        if relation == "potentially_contradictory":
            if both_dominant:
                return 3, "dominant accounts differ, but contextual incompatibility is not fully verified"
            if both_developed:
                return 2, "developed claims differ, but strongest contradiction criteria are not met"
            return 1 if both_passing else 2

    cross_rank = []
    for (i, j), r in rel.items():
        if (i == ia and j != ib) or (j == ib and i != ia):
            if r.get("relation") in {"equivalent", "compatible_materially_different"}:
                cross_rank.append(r)
    if cross_rank:
        return 2, "one article's primary responsibility cause appears as a secondary account in the other for the same outcome"

    if distinct_primary_outcomes:
        raise NonComparableOutcomes(
            "The primary responsibility accounts concern clearly distinct outcomes. No same-outcome contrast exists, so no D3 score "
            "is assigned and no contradiction is inferred.")

    raise ModuleFailure(
        D3_SCORING_FAILED,
        "The dominant responsibility accounts could not be aligned to the same specific outcome; D3 is unavailable.",
    )


def d3_extraction_status(ev: Evidence, claims: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Verifiable coverage record for D3 claim extraction (Plan Sections 4.3 and 7.4).
    A genuine zero requires that every sentence was scanned and every returned claim is
    anchored in a real sentence with a non-empty cause."""
    scanned = list(ev.stats.get("d3_scanned_sids", []))
    total = int(ev.stats.get("d3_sentences_total", len(ev.sentences)))
    sids = {s.sid for s in ev.sentences}
    unanchored = [c.get("claim_id") for c in claims if c.get("sid") not in sids]
    missing_cause = [c.get("claim_id") for c in claims if not str(c.get("cause") or "").strip()]
    return {
        "completed": bool(set(scanned) == sids and len(sids) == total and not unanchored and not missing_cause
                          and not ev.stats.get("d3_hybrid_extraction", {}).get("error")),
        "sentences_in_article": total,
        "sentences_scanned": len(set(scanned)),
        "sentences_with_claims": len({c["sid"] for c in claims if c.get("sid") in sids}),
        "claims": len(claims),
        "claims_with_specific_outcome": sum(outcome_is_specific(c.get("outcome", "")) for c in claims),
        "claims_without_specific_outcome": [c.get("claim_id") for c in claims if not outcome_is_specific(c.get("outcome", ""))],
        "claims_linked_to_adjacent_resultative_context": [c.get("claim_id") for c in claims if c.get("outcome_link")],
        "claims_recovered_via_coreference": ev.stats.get("d3_coreference_outcomes_recovered", []),
        "context_outcome_linking": ev.stats.get("d3_context_outcome_linking", {}),
        "hybrid_extraction": ev.stats.get("d3_hybrid_extraction", {}),
        "unanchored_claims": unanchored,
        "claims_missing_cause": missing_cause,
    }


def score_responsibility(eA: Evidence, eB: Evidence, cfg: Dict[str, Any], registry: ModelRegistry) -> Dict[str, Any]:
    c = cfg["D3"]
    rec: Dict[str, Any] = {
        "dimension": "D3", "scale": "0-4", "status": D3_SCORING_FAILED, "score": None,
        "config": {
            k: c[k] for k in (
                "model", "entailment_min", "contradiction_min", "compare_both_directions",
                "require_same_outcome", "require_contextual_incompatibility_for_score_4",
                "outcome_match_threshold", "outcome_match_high_semantic_threshold",
                "outcome_match_min_token_overlap", "cause_match_threshold",
                "within_article_outcome_match_threshold", "score4_min_claim_strength",
            )
        },
    }
    try:
        hybrid_nli = registry.nli() if bool(c.get("hybrid_extraction_enabled", False)) else None
        extracted_claimsA = extract_responsibility_claims(eA, hybrid_nli, c)
        extracted_claimsB = extract_responsibility_claims(eB, hybrid_nli, c)
        status_a = d3_extraction_status(eA, extracted_claimsA)
        status_b = d3_extraction_status(eB, extracted_claimsB)
        claimsA = [x for x in extracted_claimsA if outcome_is_specific(x.get("outcome", ""))]
        claimsB = [x for x in extracted_claimsB if outcome_is_specific(x.get("outcome", ""))]
        valid_ids_a, valid_ids_b = {x["claim_id"] for x in claimsA}, {x["claim_id"] for x in claimsB}
        for x in extracted_claimsA:
            x["used_for_scoring"] = x["claim_id"] in valid_ids_a
        for x in extracted_claimsB:
            x["used_for_scoring"] = x["claim_id"] in valid_ids_b
        rec["claims_A"] = extracted_claimsA
        rec["claims_B"] = extracted_claimsB
        rec["extraction"] = {
            "completed": bool(status_a["completed"] and status_b["completed"]),
            "sentences_scanned_A": status_a["sentences_scanned"],
            "sentences_scanned_B": status_b["sentences_scanned"],
            "claims_A": len(extracted_claimsA), "claims_B": len(extracted_claimsB),
            "scorable_claims_A": len(claimsA), "scorable_claims_B": len(claimsB),
            "claims_without_valid_outcome_A": len(extracted_claimsA) - len(claimsA),
            "claims_without_valid_outcome_B": len(extracted_claimsB) - len(claimsB),
            "coverage_A": status_a, "coverage_B": status_b,
        }
        if not rec["extraction"]["completed"]:
            raise ModuleFailure(
                D3_SCORING_FAILED,
                "claim extraction did not complete cleanly (unscanned sentences or unanchored claims); no zero is inferred",
            )
        # If an article contains responsibility claims but none has a validated specific
        # outcome, the system cannot safely score D3. A technical success at scanning does
        # not turn a missing consequence into a verified absence of responsibility.
        if extracted_claimsA and not claimsA:
            raise ModuleFailure(D3_SCORING_FAILED,
                                "Article A contains responsibility claims but no validated specific outcome claim")
        if extracted_claimsB and not claimsB:
            raise ModuleFailure(D3_SCORING_FAILED,
                                "Article B contains responsibility claims but no validated specific outcome claim")
        bs = int(cfg["runtime"]["batch_size"])
        enc = registry.similarity_encoder()
        score4_min_strength = int(c["score4_min_claim_strength"])

        def claim_strength(claim):
            value = 3 if claim.get("voice_provenance") == "narrator" else 1
            if claim.get("is_headline"):
                value += 4
            elif claim.get("is_lead"):
                value += 3
            elif claim.get("in_opening"):
                value += 1
            if claim.get("stance") in {"asserted", "exonerated", "denied"}:
                value += 1
            elif claim.get("stance") in {"alleged", "uncertain"}:
                value -= 1
            return max(value, 0)

        def claim_embeddings(claims):
            cause_texts = [f"{x['cause']} {x['action']}".strip() for x in claims]
            outcome_texts = [
                x["outcome"].strip() if outcome_is_specific(x.get("outcome"))
                else f"missing_outcome_{x['claim_id']}"
                for x in claims
            ]
            cause_vectors = enc.encode(cause_texts, bs) if claims else np.zeros((0, 1), dtype=np.float32)
            outcome_vectors = enc.encode(outcome_texts, bs) if claims else np.zeros((0, 1), dtype=np.float32)
            return cause_vectors, outcome_vectors

        ceA, oeA = claim_embeddings(claimsA)
        ceB, oeB = claim_embeddings(claimsB)
        within_outcome_thr = float(c.get("within_article_outcome_match_threshold", c["outcome_match_threshold"]))
        outcome_high_thr = float(c["outcome_match_high_semantic_threshold"])
        outcome_min_overlap = float(c["outcome_match_min_token_overlap"])
        gA = group_claims(claimsA, ceA, oeA, float(c["cause_match_threshold"]), within_outcome_thr,
                          outcome_high_thr, outcome_min_overlap) if claimsA else []
        gB = group_claims(claimsB, ceB, oeB, float(c["cause_match_threshold"]), within_outcome_thr,
                          outcome_high_thr, outcome_min_overlap) if claimsB else []
        for group in gA:
            for i in group["member_idx"]:
                claimsA[i]["group_index"] = group["group_index"]
                claimsA[i]["prominence"] = group["prominence"]
        for group in gB:
            for i in group["member_idx"]:
                claimsB[i]["group_index"] = group["group_index"]
                claimsB[i]["prominence"] = group["prominence"]

        cross_actor_matches, cross_actor_ambiguities, _ = match_actors(eA, eB, cfg["D2"])
        canonical_actor_map = {a: b for a, b, _ in cross_actor_matches}
        rec["cross_article_actor_matches"] = cross_actor_matches
        rec["cross_article_actor_ambiguities"] = cross_actor_ambiguities

        relations: List[Dict[str, Any]] = []
        group_rel: Dict[Tuple[int, int], Dict[str, Any]] = {}
        outcome_match_details: Dict[Tuple[int, int], Dict[str, Any]] = {}
        if claimsA and claimsB:
            outcome_sim = cos_matrix(oeA, oeB)
            cause_action_sim = cos_matrix(ceA, ceB)
            outcome_thr = float(c["outcome_match_threshold"])
            cause_thr = float(c["cause_match_threshold"])
            pairs = []
            for i in range(len(claimsA)):
                for j in range(len(claimsB)):
                    if not str(claimsA[i].get("outcome") or "").strip() or not str(claimsB[j].get("outcome") or "").strip():
                        continue
                    decision = outcome_match_decision(claimsA[i], claimsB[j], float(outcome_sim[i, j]), eA, eB, c)
                    outcome_match_details[(i, j)] = decision
                    if decision["same_outcome_candidate"]:
                        pairs.append((i, j))
            if pairs:
                nli = hybrid_nli or registry.nli()
                premises = [claimsA[i].get("nli_text") or claimsA[i]["evidence"]["text"] for i, j in pairs] + [claimsB[j].get("nli_text") or claimsB[j]["evidence"]["text"] for i, j in pairs]
                hypotheses = [claimsB[j].get("nli_text") or claimsB[j]["evidence"]["text"] for i, j in pairs] + [claimsA[i].get("nli_text") or claimsA[i]["evidence"]["text"] for i, j in pairs]
                probs = nli.predict(premises, hypotheses, bs)
                if len(probs) != 2 * len(pairs) or any(not math.isfinite(v) for p in probs for v in p.values()):
                    raise ModuleFailure(D3_SCORING_FAILED, "NLI outputs incomplete or non-finite")
                n = len(pairs)
                for k, (i, j) in enumerate(pairs):
                    ca, cb = claimsA[i], claimsB[j]
                    same_account = bool(cause_action_sim[i, j] >= cause_thr)
                    known_a, known_b = ca.get("cause_actor_id"), cb.get("cause_actor_id")
                    if known_a and known_b:
                        same_actor = canonical_actor_map.get(known_a) == known_b
                        same_account = same_account and same_actor
                    else:
                        same_actor = False

                    b_denies_a = any(
                        x.get("stance") in NEGATIVE_RESP
                        and str(x.get("outcome") or "").strip()
                        and outcome_sim[i, jj] >= outcome_thr
                        and cause_action_sim[i, jj] >= cause_thr
                        for jj, x in enumerate(claimsB)
                    )
                    a_denies_b = any(
                        x.get("stance") in NEGATIVE_RESP
                        and str(x.get("outcome") or "").strip()
                        and outcome_sim[ii, j] >= outcome_thr
                        and cause_action_sim[ii, j] >= cause_thr
                        for ii, x in enumerate(claimsA)
                    )
                    relation = classify_claim_relation(
                        ca, cb, same_account, same_actor, probs[k], probs[n + k], c,
                        b_denies_a, a_denies_b, same_outcome=True,
                        score4_same_outcome_supported=outcome_match_details[(i, j)]["score4_same_outcome_supported"],
                    )
                    strength_a, strength_b = claim_strength(ca), claim_strength(cb)
                    relation.update({
                        "claim_A": ca["claim_id"], "claim_B": cb["claim_id"],
                        "group_A": ca["group_index"], "group_B": cb["group_index"],
                        "claim_strength_A": strength_a, "claim_strength_B": strength_b,
                        "score4_min_claim_strength": score4_min_strength,
                        "claim_provenance_A": ca.get("voice_provenance"),
                        "claim_provenance_B": cb.get("voice_provenance"),
                        "claim_stance_A": ca.get("stance"), "claim_stance_B": cb.get("stance"),
                        "outcome_similarity": round(float(outcome_sim[i, j]), 4),
                        "outcome_match_decision": outcome_match_details.get((i, j), {}),
                        "cause_action_similarity": round(float(cause_action_sim[i, j]), 4),
                        "nli_A_premise_B_hypothesis": {key: round(value, 6) for key, value in probs[k].items()},
                        "nli_B_premise_A_hypothesis": {key: round(value, 6) for key, value in probs[n + k].items()},
                    })
                    relations.append(relation)
                    group_key = (ca["group_index"], cb["group_index"])
                    priority = {
                        "potentially_contradictory": 3, "equivalent": 2,
                        "compatible_materially_different": 1, "substantially_different": 0,
                    }
                    rank = (min(strength_a, strength_b), strength_a + strength_b, priority.get(relation["relation"], -1))
                    previous = group_rel.get(group_key)
                    previous_rank = (
                        (min(int(previous.get("claim_strength_A", 0)), int(previous.get("claim_strength_B", 0))),
                         int(previous.get("claim_strength_A", 0)) + int(previous.get("claim_strength_B", 0)),
                         priority.get(previous.get("relation"), -1))
                        if previous else None
                    )
                    if previous is None or rank > previous_rank:
                        group_rel[group_key] = relation
                rec["nli_model"] = nli.describe()

        primary_outcome_checks = [
            {"claim_A": claimsA[i]["claim_id"], "claim_B": claimsB[j]["claim_id"],
             "outcome_A": claimsA[i]["outcome"], "outcome_B": claimsB[j]["outcome"],
             **outcome_match_details.get((i, j), {})}
            for i in (gA[0]["member_idx"] if gA else [])
            for j in (gB[0]["member_idx"] if gB else [])
        ]
        distinct_primary_outcomes = bool(primary_outcome_checks) and all(
            item.get("clearly_distinct_outcome_candidate") for item in primary_outcome_checks
        )
        rec.update({"primary_outcome_checks": primary_outcome_checks,
                    "distinct_primary_outcomes": distinct_primary_outcomes,
                    "claims_A": extracted_claimsA, "claims_B": extracted_claimsB,
                    "scored_claim_ids_A": sorted(valid_ids_a), "scored_claim_ids_B": sorted(valid_ids_b),
                    "matched_outcome_relations": relations})
        score, rationale = d3_anchor(gA, gB, group_rel, distinct_primary_outcomes=distinct_primary_outcomes)
        if score == 4:
            primary_a = gA[0]
            primary_b = gB[0]
            key = (primary_a["group_index"], primary_b["group_index"])
            primary_relation = group_rel.get(key, {})
            if (
                primary_a.get("prominence") != "dominant"
                or primary_b.get("prominence") != "dominant"
                or not primary_relation.get("verified_incompatible")
                or not primary_relation.get("contextual_checks", {}).get("same_outcome")
                or int(primary_relation.get("claim_strength_A", 0)) < score4_min_strength
                or int(primary_relation.get("claim_strength_B", 0)) < score4_min_strength
            ):
                raise ModuleFailure(D3_SCORING_FAILED, "D3 score 4 requires contextually verified incompatibility between two dominant primary claims about the same outcome.")

        def group_out(groups, claims):
            return [
                {
                    "group_index": g["group_index"], "cause": g["cause"], "action": g["action"],
                    "outcome": g["outcome"], "prominence": g["prominence"], "rank": g["rank"],
                    "repetition": g["repetition"], "narrator_asserted": g["narrator_asserted"],
                    "claims": [claims[i]["claim_id"] for i in g["member_idx"]],
                }
                for g in groups
            ]

        ev_spans = [span for x in extracted_claimsA + extracted_claimsB
                    for span in x.get("evidence_spans", [x.get("evidence", {})]) if span]
        verified_absence = None
        if not claimsA or not claimsB:
            verified_absence = {
                "A_has_no_claims": not claimsA,
                "B_has_no_claims": not claimsB,
                "extraction_completed_both": bool(rec["extraction"]["completed"]),
                "coverage_A": rec["extraction"]["coverage_A"],
                "coverage_B": rec["extraction"]["coverage_B"],
            }
        rec.update({
            "status": STATUS_OK, "score": int(score), "rationale": rationale,
            "claims_A": extracted_claimsA, "claims_B": extracted_claimsB,
            "scored_claim_ids_A": sorted(valid_ids_a), "scored_claim_ids_B": sorted(valid_ids_b),
            "accounts_A": group_out(gA, claimsA), "accounts_B": group_out(gB, claimsB),
            "dominant_account_A": gA[0]["cause"] if gA else None,
            "dominant_account_B": gB[0]["cause"] if gB else None,
            "matched_outcome_relations": relations,
            "outcome_matching_config": {
                "minimum_semantic_similarity": float(c["outcome_match_threshold"]),
                "high_semantic_similarity": float(c["outcome_match_high_semantic_threshold"]),
                "minimum_token_overlap": float(c["outcome_match_min_token_overlap"]),
                "distinct_outcome_max_similarity": float(c["distinct_outcome_max_similarity"]),
                "rule": "high semantic similarity OR minimum semantic similarity plus lexical outcome anchor; score 4 needs explicit shared outcome evidence",
            },
            "verified_absence": verified_absence,
            "evidence_spans": ev_spans,
        })
    except NonComparableOutcomes as nc:
        rec.update({
            "status": STATUS_NON_COMPARABLE, "qc_code": D3_NON_COMPARABLE_OUTCOMES, "score": None,
            "rationale": nc.message,
            "accounts_A": [{"group_index": g["group_index"], "cause": g["cause"], "outcome": g["outcome"],
                            "prominence": g["prominence"]} for g in gA],
            "accounts_B": [{"group_index": g["group_index"], "cause": g["cause"], "outcome": g["outcome"],
                            "prominence": g["prominence"]} for g in gB],
            "evidence_spans": [span for x in extracted_claimsA + extracted_claimsB
                               for span in x.get("evidence_spans", [x.get("evidence", {})]) if span],
        })
    except ModuleFailure as mf:
        rec.update({"status": D3_SCORING_FAILED, "score": None, "error": mf.message})
    except Exception as exc:
        rec.update({"status": D3_SCORING_FAILED, "score": None, "error": f"{type(exc).__name__}: {exc}"})
    return rec


# --------------------------------------------------------------------------------------
# D4 - Source & Voice Representation
# --------------------------------------------------------------------------------------

INTERNATIONAL_ACRONYMS = re.compile(r"\b(UN|WHO|EU|ADB|ILO|WFP|IMF|UNDP|UNHCR|UNICEF|IOM|OHCHR)\b")


def role_category(text: str, speaker_kind: str = "") -> str:
    if speaker_kind == "document":
        return "document"
    words = set(norm_key(text).split())
    lemmas = words | {w[:-1] for w in words if w.endswith("s")}
    hits = [cat for cat, lex in FUNCTION_CATEGORIES.items() if lemmas & lex]
    if INTERNATIONAL_ACRONYMS.search(text) and "international" not in hits:
        hits.append("international")
    if not hits:
        return "unknown"
    order = list(FUNCTION_CATEGORIES)
    return sorted(hits, key=order.index)[0] if len(hits) == 1 else "|".join(sorted(hits, key=order.index))


def categories_compatible(a: str, b: str) -> bool:
    if a == "unknown" or b == "unknown":
        return True
    return bool(set(a.split("|")) & set(b.split("|")))


def build_sources(ev: Evidence, c: Dict[str, Any]) -> List[Dict[str, Any]]:
    sb = ev.sent_by_id()
    by_id: Dict[str, Dict[str, Any]] = {}
    excluded = ev.stats.setdefault("d4_ineligible_attributions", [])
    excluded.clear()
    for att in ev.attributions:
        if not att.get("content") or word_count(att["content"]) == 0:
            excluded.append({
                "attribution_id": att.get("attribution_id"), "reason": "no_attributed_content",
                "speaker": att.get("speaker_surface"), "unresolved": True,
            })
            continue
        nested = any(
            o is not att and o.get("sid") == att.get("sid") and o.get("content_char_start") is not None
            and att.get("speaker_char_start") is not None
            and o["content_char_start"] <= att["speaker_char_start"] < o["content_char_end"]
            and o.get("speaker_eligible", True)
            for o in ev.attributions
        )
        if nested:
            excluded.append({"attribution_id": att["attribution_id"], "reason": "nested_inside_other_attribution"})
            continue
        if att.get("speaker_eligible") is False:
            unresolved = (att.get("speaker_identity") == "UNIDENTIFIED"
                          or str(att.get("speaker_identity", "")).startswith("UNRESOLVED_PRONOUN:"))
            excluded.append({
                "attribution_id": att["attribution_id"],
                "reason": "speaker_unresolved" if unresolved else "speaker_not_person_group_or_document",
                "unresolved": unresolved,
                "speaker": att.get("speaker_surface"), "basis": att.get("speaker_eligibility_basis"),
            })
            continue
        ident = att["speaker_identity"]
        src = by_id.setdefault(ident, {
            "source_identity": ident, "attributions": [], "descriptors": set(),
            "surfaces": set(), "kind": att.get("speaker_kind"),
        })
        src["attributions"].append(att)
        if att.get("descriptor"):
            src["descriptors"].add(att["descriptor"])
        if att.get("speaker_surface"):
            src["surfaces"].add(att["speaker_surface"])
    total_words = sum(word_count(a["content"]) for s in by_id.values() for a in s["attributions"]) or 1
    out = []
    for ident, src in by_id.items():
        atts = src["attributions"]
        sents = [sb[a["sid"]] for a in atts if a.get("sid") in sb]
        words = sum(word_count(a["content"]) for a in atts)
        descriptor = sorted(src["descriptors"], key=lambda d: (-len(d.split()) if len(d.split()) <= 12 else 99, d))[0] if src["descriptors"] else ""
        descriptor = " ".join(descriptor.split()[:12])
        if not descriptor and ident in ev.descriptors:
            descriptor = ev.descriptors[ident]
        if not descriptor:
            descriptor = str(src["kind"] or "source").replace("_", " ")
        content = " ".join(a["content"] for a in atts)
        excerpt = " ".join(content.split()[: int(c["role_content_words"])])
        in_headline = any(s.is_headline for s in sents)
        in_lead = any(s.is_lead for s in sents)
        share = words / total_words
        if in_headline or in_lead or (share >= float(c["dominant_share_min"]) and len(atts) >= 2):
            prom = "dominant"
        elif len(atts) >= int(c["supporting_min_attributions"]) or words >= int(c["supporting_min_words"]):
            prom = "supporting"
        else:
            prom = "passing"
        cat_text = " ".join([descriptor] + sorted(src["surfaces"]) + [ident.split(":", 1)[-1].replace("_", " ")])
        out.append({
            "source_identity": ident, "speaker_kind": src["kind"], "surface_forms": sorted(src["surfaces"]),
            "role_descriptor": descriptor, "role_category_audit": role_category(cat_text, src["kind"] or ""),
            "role_description": f"{descriptor} on: {excerpt}", "prominence": prom,
            "contribution_excerpt": excerpt,
            "attribution_ids": [a["attribution_id"] for a in atts],
            "n_attributions": len(atts), "content_words": words, "content_share": round(share, 4),
            "in_headline": in_headline, "in_lead": in_lead,
            "first_order": min((s.order for s in sents), default=10 ** 6),
            "evidence": [
                ev.span_record(
                    sb[a["sid"]], a["content_char_start"], a["content_char_end"], "attributed_content",
                    speaker=a.get("speaker_surface"), speaker_identity=ident, attribution_type=a["type"],
                    verb=a.get("verb"), resolution=a.get("resolution"),
                )
                for a in atts if a.get("sid") in sb
            ],
        })
    rank = {"dominant": 0, "supporting": 1, "passing": 2}
    out.sort(key=lambda x: (rank[x["prominence"]], -int(x["in_headline"] or x["in_lead"]), -x["content_words"], x["first_order"]))
    return out


def d4_anchor(srcA: List[Dict[str, Any]], srcB: List[Dict[str, Any]],
              matches: List[Tuple[int, int, float]],
              verified_absence: Optional[Dict[str, Any]] = None) -> Tuple[int, str]:
    """Set-based dominant-perspective matching supporting multiple dominant sources per article."""
    if not srcA and not srcB:
        va = verified_absence or {}
        if not (va.get("A_cites_no_sources") and va.get("B_cites_no_sources")
                and va.get("extraction_completed_both") is True):
            # Plan Section 4.3: absence may only be scored when extraction completed and
            # the absence itself was verified; otherwise D4 is unavailable.
            raise ModuleFailure(
                D4_SCORING_FAILED,
                "no source perspectives were built for either article and absence of cited sources could not be verified",
            )
        return 0, "both articles verified to cite no eligible sources"

    if not srcA or not srcB:
        va = verified_absence or {}
        empty_status = va.get("accounting_B") if not srcB else va.get("accounting_A")
        if not empty_status or empty_status.get("completed") is not True:
            # One-sided scoring assumes the empty side was verified to cite nothing.
            raise ModuleFailure(
                D4_SCORING_FAILED,
                "one article has no built source perspectives and its attribution accounting did not close",
            )
        sources = srcA or srcB
        levels = {x["prominence"] for x in sources}
        if "dominant" in levels or "supporting" in levels:
            return 2, "one-sided substantive/dominant source perspectives; the other article has no cited source perspective"
        return 1, "one article contains only passing cited voice(s)"

    map_a = {i: j for i, j, _ in matches}
    map_b = {j: i for i, j, _ in matches}
    shifts = [(i, j) for i, j, _ in matches if srcA[i]["prominence"] != srcB[j]["prominence"]]
    unmatched_a = [x for i, x in enumerate(srcA) if i not in map_a]
    unmatched_b = [x for j, x in enumerate(srcB) if j not in map_b]
    unmatched = unmatched_a + unmatched_b

    domA = {i for i, x in enumerate(srcA) if x["prominence"] == "dominant"}
    domB = {j for j, x in enumerate(srcB) if x["prominence"] == "dominant"}
    dom_matches = {(i, j) for i, j, _ in matches if i in domA and j in domB}

    if domA and domB:
        # All dominant sources on both sides must match without prominence shifts or unmatched non-passing roles
        all_dom_matched = len(dom_matches) == len(domA) and len(dom_matches) == len(domB)
        dom_shift = any(srcA[i]["prominence"] != srcB[j]["prominence"] for i, j in dom_matches)
        if all_dom_matched and not dom_shift:
            if not unmatched and not shifts:
                return 0, "equivalent dominant functional perspectives at comparable salience"
            if not shifts and all(x["prominence"] == "passing" for x in unmatched):
                return 1, "same dominant source-role perspective(s); unmatched differences are limited to passing voices"
            return 2, f"dominant perspective(s) match, but secondary roles or prominence differ (shifts={len(shifts)})"

        if dom_matches:
            return 2, "dominant functional perspective overlaps partially or with prominence shift"

        # Dominant voices do not overlap: check whether any matched role is supporting
        if not matches:
            return 4, "entirely disjoint functional perspectives with distinct dominant evidentiary voices"
        if any(srcA[i]["prominence"] == "supporting" or srcB[j]["prominence"] == "supporting" for i, j, _ in matches):
            return 2, "dominant cited perspectives differ and a matched role involves a supporting source"
        return 3, "distinct dominant source roles, with limited peripheral role overlap"

    if not matches:
        levels = {x["prominence"] for x in (srcA + srcB)}
        if levels <= {"passing"}:
            return 1, "only passing cited voices differ; neither article has a dominant source perspective"
        return 2, "substantive source perspectives differ, but distinct dominant voices are not established"

    if not shifts and not unmatched:
        return 0, "equivalent functional roles at comparable prominence; no dominant role is present"
    if not shifts and all(x["prominence"] == "passing" for x in unmatched):
        return 1, "unmatched differences are limited to passing voices; no dominant role is present"
    return 2, f"material prominence shifts or unmatched substantive roles; distinct dominant voices are not established (shifts={len(shifts)})"


def d4_extraction_status(ev: Evidence, sources: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Account for each detected cue and each attribution; completion is not recall."""
    cues = ev.stats.get("attribution_cues")
    excluded = list(ev.stats.get("d4_ineligible_attributions", []))
    built_ids = {aid for s in sources for aid in s.get("attribution_ids", [])}
    excluded_by_id = {a.get("attribution_id"): a for a in excluded}
    reported_ids = {a.get("attribution_id") for a in ev.attributions}
    link_map: Dict[str, set] = {}
    for att in ev.attributions:
        for cue in att.get("cue_ids", []):
            link_map.setdefault(cue, set()).add(att["attribution_id"])
    evidence = []
    for cue_id, cue in (cues or {}).items():
        ids = link_map.get(cue_id, set())
        state, reason = "unresolved", "no_attribution_record_for_cue"
        if cue.get("unresolved_reason"):
            reason = cue["unresolved_reason"]
        elif any(excluded_by_id.get(i, {}).get("unresolved") for i in ids):
            reason = next(excluded_by_id[i]["reason"] for i in sorted(ids)
                          if excluded_by_id.get(i, {}).get("unresolved"))
        elif ids & built_ids:
            state, reason = "resolved", "linked_to_eligible_source"
        elif ids and ids <= set(excluded_by_id):
            state, reason = "excluded", "legitimate_source_exclusion"
        elif cue.get("exclusion_reason"):
            state, reason = "excluded", cue["exclusion_reason"]
        evidence.append({**cue, "cue_id": cue_id, "state": state, "reason": reason, "attribution_ids": sorted(ids)})
    unresolved = sum(e["state"] == "unresolved" for e in evidence)
    linked_ids = set().union(*link_map.values()) if link_map else set()
    unlinked_attributions = sorted(reported_ids - linked_ids, key=str)
    accounted_ids = built_ids | set(excluded_by_id)
    closed = (isinstance(cues, dict) and accounted_ids == reported_ids and None not in reported_ids
              and not (built_ids & set(excluded_by_id)) and not (set(link_map) - set(cues))
              and not unlinked_attributions and not unresolved
              and not any(a.get("unresolved") for a in excluded))
    return {
        "completed": bool(closed),
        "attributions": len(ev.attributions),
        "built_into_sources": len(built_ids),
        "excluded_attributions": len(excluded),
        "accounted": len(accounted_ids),
        "exclusion_reasons": sorted({str(x.get("reason")) for x in excluded}),
        "attribution_cues": len(evidence),
        "unresolved_cues": unresolved,
        "unresolved_reason_counts": dict(sorted(collections.Counter(
            e["reason"] for e in evidence if e["state"] == "unresolved").items())),
        "unregistered_candidate_verbs": len(ev.stats.get("d4_unregistered_candidate_verbs", [])),
        "unlinked_attributions": unlinked_attributions,
        "cue_audit": evidence,
        "note": "Coverage is relative to detected cues, not proof of exhaustive source recall.",
    }


def role_context_check(a: Dict[str, Any], b: Dict[str, Any], contribution_similarity: float,
                       c: Dict[str, Any]) -> Dict[str, Any]:
    def terms(text: str) -> set:
        return {t for t in re.findall(r"(?u)\b[^\W\d_]{4,}\b", text.lower())
                if t not in {"that", "this", "with", "from", "have", "were", "they", "will",
                             "said", "their", "there", "would", "about", "after", "been", "which"}}
    shared = sorted(terms(a["contribution_excerpt"]) & terms(b["contribution_excerpt"]))
    accepted = (bool(a["contribution_excerpt"] and b["contribution_excerpt"])
                and (contribution_similarity >= float(c["role_context_strong_similarity"])
                     or (contribution_similarity >= float(c["role_context_min_similarity"])
                         and len(shared) >= int(c["role_context_min_shared_terms"]))))
    return {"passed": accepted, "contribution_similarity": round(float(contribution_similarity), 4),
            "shared_contribution_terms": shared}


def score_source_voice(eA: Evidence, eB: Evidence, cfg: Dict[str, Any], registry: ModelRegistry) -> Dict[str, Any]:
    c = cfg["D4"]
    rec: Dict[str, Any] = {
        "dimension": "D4", "scale": "0-4", "status": D4_SCORING_FAILED, "score": None,
        "matching": "maximum total eligible similarity, one-to-one, unmatched allowed",
        "role_match_threshold": c["role_match_threshold"],
        "role_category_mode": c.get("role_category_mode", "audit_only"),
        "speaker_eligibility": "NER + WordNet person/group/organisation/document (open vocabulary)",
    }
    try:
        srcA, srcB = build_sources(eA, c), build_sources(eB, c)
        status_a, status_b = d4_extraction_status(eA, srcA), d4_extraction_status(eB, srcB)
        verified_absence = (
            {
                "A_cites_no_sources": not srcA, "B_cites_no_sources": not srcB,
                "extraction_completed_both": bool(status_a["completed"] and status_b["completed"]),
                "accounting_A": status_a, "accounting_B": status_b,
            }
            if (not srcA or not srcB) else None
        )
        accounting_closed = bool(status_a["completed"] and status_b["completed"])
        rec["extraction"] = {
            "completed": accounting_closed,
            "gate": "enforced",
            "attributions_A": len(eA.attributions), "attributions_B": len(eB.attributions),
            "sources_A": len(srcA), "sources_B": len(srcB),
            "accounting_A": status_a, "accounting_B": status_b,
            "ineligible_attributions_A": list(eA.stats.get("d4_ineligible_attributions", [])),
            "ineligible_attributions_B": list(eB.stats.get("d4_ineligible_attributions", [])),
            "entity_aliases_A": eA.stats.get("d4_entity_aliases", {}),
            "entity_aliases_B": eB.stats.get("d4_entity_aliases", {}),
            "fastcoref_A": eA.stats.get("d4_fastcoref", {}),
            "fastcoref_B": eB.stats.get("d4_fastcoref", {}),
        }
        # Plan Sections 8.5 and 9.2: if source extraction or attribution fails, D4 is
        # unavailable and the final NDS is NULL. A numerical anchor is therefore assigned
        # only after both articles' attribution accounting has closed.
        if not accounting_closed:
            rec.update(sources_A=srcA, sources_B=srcB)
            raise ModuleFailure(
                D4_SCORING_FAILED,
                "attribution accounting did not close, so source extraction cannot be treated as "
                f"complete (A {status_a['accounted']}/{status_a['attributions']} accounted, "
                f"B {status_b['accounted']}/{status_b['attributions']} accounted; "
                f"unresolved cues A={status_a['unresolved_cues']}, "
                f"B={status_b['unresolved_cues']})",
            )
        matches: List[Tuple[int, int, float]] = []
        sim = np.zeros((len(srcA), len(srcB)))
        if srcA and srcB:
            enc = registry.similarity_encoder()
            bs = int(cfg["runtime"]["batch_size"])
            ea = enc.encode([x["role_description"] for x in srcA], bs)
            eb = enc.encode([x["role_description"] for x in srcB], bs)
            sim_desc = cos_matrix(ea, eb)
            da = enc.encode([x["role_descriptor"] for x in srcA], bs)
            db = enc.encode([x["role_descriptor"] for x in srcB], bs)
            sim_role = cos_matrix(da, db)
            xa = enc.encode([x["contribution_excerpt"] for x in srcA], bs)
            xb = enc.encode([x["contribution_excerpt"] for x in srcB], bs)
            sim_contribution = cos_matrix(xa, xb)
            wd, wc = float(c.get("descriptor_weight", 0.7)), float(c.get("description_weight", 0.3))
            sim = (wd * sim_role + wc * sim_desc) / (wd + wc)
            rec["role_similarity"] = {
                "formula": f"({wd} * cos(descriptor) + {wc} * cos(role_description)) / {wd + wc}",
                "descriptor_matrix": np.round(sim_role, 4).tolist(),
                "role_description_matrix": np.round(sim_desc, 4).tolist(),
                "combined_matrix": np.round(sim, 4).tolist(),
                "contribution_matrix": np.round(sim_contribution, 4).tolist(),
            }
            allowed = sim >= float(c["role_match_threshold"])
            veto = c.get("role_category_mode", "audit_only") == "veto" or c.get("use_role_category_compatibility_check", False)
            vetoed = []
            contextual = []
            for i, a in enumerate(srcA):
                for j, b in enumerate(srcB):
                    if allowed[i, j]:
                        check = role_context_check(a, b, float(sim_contribution[i, j]), c)
                        contextual.append({"source_A": a["source_identity"], "source_B": b["source_identity"], **check})
                        if not check["passed"]:
                            allowed[i, j] = False
                    if allowed[i, j] and not categories_compatible(a["role_category_audit"], b["role_category_audit"]):
                        vetoed.append({
                            "source_A": a["source_identity"], "source_B": b["source_identity"],
                            "category_A": a["role_category_audit"], "category_B": b["role_category_audit"],
                            "similarity": round(float(sim[i, j]), 4),
                        })
                        if veto:
                            allowed[i, j] = False
            rec["role_context_audit"] = contextual
            matches = max_weight_assignment(sim, allowed)
            rec["category_audit"] = {
                "mode": "veto" if veto else "audit_only",
                "pairs_above_threshold_with_different_audit_categories": vetoed,
                "note": ("categories removed these pairs from matching (contextual check active)" if veto
                         else "categories are reported for audit only and did not affect matching (ablation)"),
            }
        score, rationale = d4_anchor(srcA, srcB, matches, verified_absence)
        mA = {i: j for i, j, _ in matches}
        mB = {j: i for i, j, _ in matches}

        def sout(s):
            return {k: v for k, v in s.items() if k != "first_order"}

        rec.update({
            "status": STATUS_OK, "score": int(score), "rationale": rationale,
            "sources_A": [sout(s) for s in srcA], "sources_B": [sout(s) for s in srcB],
            "one_to_one_matches": [
                {
                    "source_A": srcA[i]["source_identity"], "source_B": srcB[j]["source_identity"],
                    "role_A": srcA[i]["role_description"], "role_B": srcB[j]["role_description"],
                    "prominence_A": srcA[i]["prominence"], "prominence_B": srcB[j]["prominence"],
                    "similarity": round(s, 4),
                }
                for i, j, s in matches
            ],
            "unmatched_roles_A": [srcA[i]["source_identity"] for i in range(len(srcA)) if i not in mA],
            "unmatched_roles_B": [srcB[j]["source_identity"] for j in range(len(srcB)) if j not in mB],
            "dominant_A": [x["source_identity"] for x in srcA if x["prominence"] == "dominant"],
            "dominant_B": [x["source_identity"] for x in srcB if x["prominence"] == "dominant"],
            "verified_absence": verified_absence,
            "evidence_spans": [e for s in srcA + srcB for e in s["evidence"]],
            "note": "Source identities are preserved separately from functional-role descriptions.",
        })
    except ModuleFailure as mf:
        rec.update({"status": D4_SCORING_FAILED, "score": None, "error": mf.message})
    except Exception as exc:
        rec.update({"status": D4_SCORING_FAILED, "score": None, "error": f"{type(exc).__name__}: {exc}"})
    return rec


# --------------------------------------------------------------------------------------
# Stage 5 - QC, Stage 6 - Composite
# --------------------------------------------------------------------------------------

DIMENSION_KEYS = ("D1", "D2", "D3", "D4")


def compute_nds(d1: float, d2: Optional[float], d3: float, d4: float, d2_na: bool,
                decimals: int = 2) -> Tuple[float, int]:
    """Original full NDS formula; kept unchanged for backward compatibility."""
    if d2_na:
        return round(100.0 * (d1 + d3 + d4) / 12.0, decimals), 3
    if d2 is None:
        raise ValueError("D2 missing without valid N/A")
    return round(100.0 * (d1 + d2 + d3 + d4) / 16.0, decimals), 4


def _is_finite_score(value: Any) -> bool:
    return isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool) and math.isfinite(float(value))


def is_valid_dimension_score(name: str, dim: Dict[str, Any]) -> bool:
    """A dimension contributes only when status=OK and its score is within the prescribed 0–4 scale."""
    if not isinstance(dim, dict) or dim.get("status") != STATUS_OK:
        return False
    value = dim.get("score")
    if not _is_finite_score(value) or not 0.0 <= float(value) <= 4.0:
        return False
    if name in {"D1", "D3", "D4"}:
        return isinstance(value, (int, np.integer)) and not isinstance(value, bool)
    if name == "D2":
        return isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool)
    return False


def _dimension_reason(name: str, dim: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    d = dim if isinstance(dim, dict) else {}
    status = d.get("status", "NOT_RUN")
    qc_code = d.get("qc_code")
    error = d.get("error")
    availability = dims_summary({name: d}).get(name, {}).get("availability", "NOT_RUN") if d else "NOT_RUN"
    text = f"{status} {qc_code or ''} {error or ''}".lower()
    technical_markers = (
        "runtimeerror", "modulenotfounderror", "importerror", "cuda", "out of memory",
        "tokenizer", "model failed", "model load", "not installed", "inference error",
        "device-side", "connectionerror", "exception:", "traceback",
    )
    if status == STATUS_NON_COMPARABLE:
        category = "NON_COMPARABLE"
    elif name == "D2" and status == STATUS_NA and qc_code == D2_NA_VALID:
        category = "VALID_NOT_APPLICABLE"
    elif any(marker in text for marker in technical_markers):
        category = "TECHNICAL_FAILURE"
    elif availability in {"INSUFFICIENT_COMPARABLE_EVIDENCE", "UNRESOLVED_ATTRIBUTIONS"}:
        category = "EVIDENCE_INSUFFICIENT"
    elif status == "NOT_RUN":
        category = "NOT_RUN"
    elif status == STATUS_OK:
        category = "INVALID_SCORE_RECORD"
    else:
        category = "UNAVAILABLE_OR_RULE_UNMET"
    return {
        "status": status,
        "qc_code": qc_code,
        "availability": availability,
        "category": category,
        "error": error,
    }


def composite_availability(dims: Optional[Dict[str, Dict[str, Any]]], decimals: int = 2) -> Dict[str, Any]:
    """Describe which dimensions can contribute without imputing any missing score."""
    dims = dims or {}
    d2 = dims.get("D2") or {}
    d2_na = d2.get("status") == STATUS_NA and d2.get("qc_code") == D2_NA_VALID
    applicable_names = [k for k in DIMENSION_KEYS if not (k == "D2" and d2_na)]
    available_names = [k for k in applicable_names if is_valid_dimension_score(k, dims.get(k) or {})]
    missing_names = [k for k in applicable_names if k not in available_names]
    not_applicable_names = ["D2"] if d2_na else []
    scores = {k: float((dims.get(k) or {}).get("score")) for k in available_names}
    reasons = {k: _dimension_reason(k, dims.get(k)) for k in missing_names}
    technical = [k for k in missing_names if reasons[k]["category"] == "TECHNICAL_FAILURE"]
    insufficient = [k for k in missing_names if reasons[k]["category"] == "EVIDENCE_INSUFFICIENT"]
    non_comparable = [k for k in missing_names if reasons[k]["category"] == "NON_COMPARABLE"]
    applicable_count = len(applicable_names)
    available_count = len(available_names)
    # Report both literal coverage of the four-dimension framework and coverage
    # among dimensions applicable under the approved D2-N/A exception.
    coverage = 100.0 * available_count / len(DIMENSION_KEYS)
    applicable_coverage = (100.0 * available_count / applicable_count) if applicable_count else 0.0
    total = sum(scores.values())
    divergent = [k for k, v in scores.items() if v > 0.0]
    zero = [k for k, v in scores.items() if v == 0.0]

    if applicable_count > 0 and available_count == applicable_count:
        nds_type = "FULL_D2_NA" if d2_na else "FULL_4D"
        status = "FULL"
    elif available_count >= 2:
        nds_type = f"PARTIAL_{available_count}D"
        status = "PARTIAL"
    elif available_count == 1:
        nds_type = "DETECTION_ONLY"
        status = "DETECTION_ONLY"
    else:
        nds_type = "UNAVAILABLE"
        status = "UNAVAILABLE"

    pattern = "+".join(available_names) if available_names else "NONE"
    if status == "PARTIAL":
        comparison_group = f"PARTIAL_{pattern}" + ("__D2_NA" if d2_na else "")
    else:
        comparison_group = nds_type
    lower = upper = None
    if available_count > 0 and applicable_count > 0:
        lower = 100.0 * total / (4.0 * applicable_count)
        upper = 100.0 * (total + 4.0 * len(missing_names)) / (4.0 * applicable_count)

    return {
        "status": status,
        "nds_type": nds_type,
        "d2_na": d2_na,
        "applicable_dimension_names": applicable_names,
        "not_applicable_dimensions": not_applicable_names,
        "available_dimension_names": available_names,
        "missing_dimensions": missing_names,
        "available_dimensions": available_count,
        "applicable_dimensions": applicable_count,
        "dimension_coverage": round(coverage, 2),
        "applicable_coverage": round(applicable_coverage, 2),
        "coverage_pattern": pattern,
        "comparison_group": comparison_group,
        "scores": scores,
        "score_sum": total,
        "divergence_detected": (any(v > 0.0 for v in scores.values()) if available_count else None),
        "divergent_dimensions": divergent,
        "zero_dimensions": zero,
        "missing_dimension_reasons": reasons,
        "technical_failure_dimensions": technical,
        "evidence_insufficient_dimensions": insufficient,
        "non_comparable_dimensions": non_comparable,
        "lower_bound": round(lower, decimals) if lower is not None else None,
        "upper_bound": round(upper, decimals) if upper is not None else None,
        "partial_contains_technical_failure": bool(technical),
    }


def calculate_composite(dims: Dict[str, Dict[str, Any]], decimals: int = 2) -> Dict[str, Any]:
    """Calculate full or 2D/3D partial NDS; one dimension is detection-only, never a composite."""
    profile = composite_availability(dims, decimals)
    count = profile["available_dimensions"]
    applicable = profile["applicable_dimensions"]
    scores = profile["scores"]
    nds_full = None
    nds_partial = None
    final_nds = None
    denominator = None
    weights: Dict[str, float] = {}

    if profile["status"] == "FULL":
        if profile["d2_na"]:
            nds, _ = compute_nds(
                scores["D1"], None, scores["D3"], scores["D4"], True, decimals
            )
            denominator = 12
            weights = {k: 1.0 / 3.0 for k in profile["available_dimension_names"]}
        else:
            nds, _ = compute_nds(
                scores["D1"], scores["D2"], scores["D3"], scores["D4"], False, decimals
            )
            denominator = 16
            weights = {k: 0.25 for k in profile["available_dimension_names"]}
        nds_full = final_nds = nds
    elif profile["status"] == "PARTIAL":
        denominator = 4 * count
        nds_partial = final_nds = round(100.0 * profile["score_sum"] / denominator, decimals)
        weights = {k: 1.0 / count for k in profile["available_dimension_names"]}
    elif profile["status"] in {"DETECTION_ONLY", "UNAVAILABLE"}:
        # Intentionally no composite. A single dimension can still establish observed divergence.
        pass

    return {
        **profile,
        "NDS_FULL": nds_full,
        "NDS_PARTIAL": nds_partial,
        "final_NDS": final_nds,
        "denominator": denominator,
        "weights": {k: round(v, 6) for k, v in weights.items()},
        "scoring_type": profile["nds_type"],
    }


def any_required_module_failed(dims: Dict[str, Dict[str, Any]]) -> List[str]:
    fails = []
    for k, d in dims.items():
        if d["status"] == STATUS_OK:
            continue
        if k == "D2" and d["status"] == STATUS_NA and d.get("qc_code") == D2_NA_VALID:
            continue
        if k == "D3" and d["status"] == STATUS_NON_COMPARABLE and d.get("qc_code") == D3_NON_COMPARABLE_OUTCOMES:
            continue
        fails.append(d["status"] if str(d["status"]).endswith("FAILED") else f"{k}_SCORING_FAILED")
        if d.get("qc_code") == NO_COMPARABLE_PORTRAYAL:
            fails.append(NO_COMPARABLE_PORTRAYAL)
    return fails

def evidence_span_matches(e: Dict[str, Any], articles_by_side: Dict[str, Article]) -> bool:
    article = articles_by_side.get(e.get("article"))
    name = e.get("field")
    start, end, text = e.get("char_start"), e.get("char_end"), e.get("text")
    if article is None or name not in {"headline", "body"} or type(start) is not int or type(end) is not int:
        return False
    field_text = article.headline if name == "headline" else article.body
    return bool(0 <= start < end <= len(field_text) and isinstance(text, str)
                and text.strip() and field_text[start:end] == text)


def nested_evidence_spans(item: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(item, dict):
        if {"article", "field", "char_start", "char_end", "text", "kind"} <= item.keys():
            yield item
        else:
            for value in item.values():
                yield from nested_evidence_spans(value)
    elif isinstance(item, (tuple, list)):
        for value in item:
            yield from nested_evidence_spans(value)


def validate_ranges_and_evidence(alignment: Dict[str, Any], dims: Dict[str, Dict[str, Any]], nds: Optional[float],
                                 applicable: Optional[int], A: Article, B: Article,
                                 decimals: int = 2) -> List[Dict[str, Any]]:
    checks: List[Dict[str, Any]] = []
    profile = composite_availability(dims, decimals)
    composite = calculate_composite(dims, decimals)

    def chk(name: str, ok: bool, detail: str = ""):
        checks.append({"check": name, "passed": bool(ok), "detail": detail})

    chk(
        "event_alignment_valid",
        alignment.get("similarity") is not None and alignment.get("threshold") is not None
        and bool(alignment.get("model")) and int(alignment.get("n_words") or 0) == 200
        and alignment.get("include_headline") is False,
        f"similarity={alignment.get('similarity')} threshold={alignment.get('threshold')} n_words={alignment.get('n_words')}",
    )
    for k in DIMENSION_KEYS:
        d = dims.get(k) or {}
        if d.get("status") == STATUS_OK:
            valid = is_valid_dimension_score(k, d)
            chk(f"{k}_score_valid_0_4", valid, str(d.get("score")))
        else:
            chk(f"{k}_missing_score_is_not_imputed", d.get("score") is None,
                f"status={d.get('status')} score={d.get('score')}")

    d2 = dims.get("D2") or {}
    d2_na = d2.get("status") == STATUS_NA and d2.get("qc_code") == D2_NA_VALID
    if d2_na:
        chk(
            "D2_NA_only_after_successful_matching",
            "actor_matching" in d2 and not d2.get("shared_actor_ids"),
        )
    elif d2.get("status") == STATUS_NA:
        chk("D2_unapproved_NA_is_not_accepted", False, str(d2.get("qc_code")))

    for k, d in dims.items():
        if d.get("status") != STATUS_OK:
            continue
        has_ev = bool(d.get("evidence_spans")) or bool(d.get("verified_absence"))
        chk(f"{k}_evidence_or_verified_absence", has_ev)
        all_spans = list(d.get("evidence_spans") or []) + list(nested_evidence_spans(d))
        invalid = next((e for e in all_spans if not evidence_span_matches(e, {"A": A, "B": B})), None)
        chk(f"{k}_evidence_matches_frozen_text", invalid is None,
            "" if invalid is None else f"{invalid.get('article')}:{invalid.get('field')}:"
                                       f"{invalid.get('char_start')}–{invalid.get('char_end')}")

    d3 = dims.get("D3") or {}
    if d3.get("status") == STATUS_OK and d3.get("score") == 0 and d3.get("verified_absence"):
        chk("D3_zero_absence_requires_successful_extraction", d3.get("extraction", {}).get("completed") is True)
    if d3.get("status") == STATUS_OK and d3.get("score") == 4:
        primary_a = (d3.get("accounts_A") or [{}])[0].get("group_index")
        primary_b = (d3.get("accounts_B") or [{}])[0].get("group_index")
        accounts_a = d3.get("accounts_A") or []
        accounts_b = d3.get("accounts_B") or []
        both_primary_dominant = bool(
            accounts_a and accounts_b
            and accounts_a[0].get("prominence") == "dominant"
            and accounts_b[0].get("prominence") == "dominant"
        )
        chk(
            "D3_score4_requires_dominant_primary_same_outcome_incompatibility",
            both_primary_dominant and any(
                r.get("verified_incompatible") and r.get("group_A") == primary_a and r.get("group_B") == primary_b
                and r.get("contextual_checks", {}).get("same_outcome") is True
                and r.get("contextual_checks", {}).get("score4_same_outcome_supported") is True
                and int(r.get("claim_strength_A", 0)) >= int(r.get("score4_min_claim_strength", 3))
                and int(r.get("claim_strength_B", 0)) >= int(r.get("score4_min_claim_strength", 3))
                for r in d3.get("matched_outcome_relations", [])
            ),
        )
    d4 = dims.get("D4") or {}
    if d4.get("status") == STATUS_OK:
        chk("D4_extraction_accounting_closed_before_score", d4.get("extraction", {}).get("completed") is True)
    if d4.get("status") == STATUS_OK and d4.get("score") == 0 and d4.get("verified_absence"):
        chk("D4_zero_absence_requires_successful_extraction", d4.get("extraction", {}).get("completed") is True)
    if d4.get("status") == STATUS_OK and d4.get("score") == 4:
        sources_a = d4.get("sources_A", [])
        sources_b = d4.get("sources_B", [])
        has_dom_a = any(x.get("prominence") == "dominant" for x in sources_a)
        has_dom_b = any(x.get("prominence") == "dominant" for x in sources_b)
        no_matches = not d4.get("one_to_one_matches")
        chk("D4_score4_requires_distinct_dominant_voices_and_no_role_matches", has_dom_a and has_dom_b and no_matches)

    if nds is not None:
        chk("NDS_within_0_100", 0.0 <= nds <= 100.0, str(nds))
        chk("applicable_dimension_count", applicable == profile["applicable_dimensions"],
            f"{applicable} vs {profile['applicable_dimensions']}")
        chk("at_least_two_valid_dimensions_for_composite", profile["available_dimensions"] >= 2)
        chk("composite_matches_policy", abs(float(nds) - float(composite["final_NDS"])) < 1e-9,
            f"reported={nds} expected={composite['final_NDS']} type={composite['nds_type']}")
        chk("partial_bounds_contain_score", composite["lower_bound"] is not None
            and composite["upper_bound"] is not None
            and composite["lower_bound"] - 1e-9 <= nds <= composite["upper_bound"] + 1e-9)
        chk("no_missing_dimensions_imputed", all(
            (dims.get(k) or {}).get("status") == STATUS_OK or k not in profile["available_dimension_names"]
            for k in DIMENSION_KEYS
        ))
    return checks

def composite_public_fields(composite: Dict[str, Any]) -> Dict[str, Any]:
    """Stable, documented result fields shared by scored and unscored pair records."""
    return {
        "NDS_TYPE": composite.get("nds_type"),
        "scoring_type": composite.get("scoring_type", composite.get("nds_type")),
        "available_dimensions": composite.get("available_dimensions"),
        "available_dimension_names": composite.get("available_dimension_names", []),
        "missing_dimensions": composite.get("missing_dimensions", []),
        "not_applicable_dimensions": composite.get("not_applicable_dimensions", []),
        "applicable_dimensions": composite.get("applicable_dimensions"),
        "dimension_coverage_percent": composite.get("dimension_coverage"),
        "applicable_coverage_percent": composite.get("applicable_coverage"),
        "coverage_pattern": composite.get("coverage_pattern"),
        "comparison_group": composite.get("comparison_group"),
        "NDS_LOWER_BOUND": composite.get("lower_bound"),
        "NDS_UPPER_BOUND": composite.get("upper_bound"),
        "DIVERGENCE_DETECTED": composite.get("divergence_detected"),
        "divergent_dimensions": composite.get("divergent_dimensions", []),
        "zero_dimensions": composite.get("zero_dimensions", []),
        "missing_dimension_reasons": composite.get("missing_dimension_reasons", {}),
        "technical_failure_dimensions": composite.get("technical_failure_dimensions", []),
        "evidence_insufficient_dimensions": composite.get("evidence_insufficient_dimensions", []),
        "non_comparable_dimensions": composite.get("non_comparable_dimensions", []),
        "partial_contains_technical_failure": composite.get("partial_contains_technical_failure", False),
        "weights": composite.get("weights", {}),
        "denominator": composite.get("denominator"),
    }


def null_result(pair_id: str, status: str, A: Optional[Article], B: Optional[Article], cfg: Dict[str, Any],
                alignment: Optional[Dict[str, Any]] = None, dims: Optional[Dict[str, Any]] = None,
                failure_codes: Optional[List[str]] = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    r = base_result(pair_id, A, B, cfg)
    profile = composite_availability(dims or {})
    r.update({
        "event_alignment": alignment, "dimensions": dims_summary(dims) if dims else None,
        "applicable_dimensions": profile["applicable_dimensions"],
        "final_NDS": None, "NDS_FULL": None, "NDS_PARTIAL": None,
        "NDS_TYPE": "UNAVAILABLE", "scoring_type": "UNAVAILABLE",
        "available_dimensions": profile["available_dimensions"],
        "available_dimension_names": profile["available_dimension_names"],
        "missing_dimensions": profile["missing_dimensions"],
        "not_applicable_dimensions": profile["not_applicable_dimensions"],
        "dimension_coverage_percent": profile["dimension_coverage"],
        "applicable_coverage_percent": profile["applicable_coverage"],
        "coverage_pattern": profile["coverage_pattern"],
        "comparison_group": profile["comparison_group"],
        "NDS_LOWER_BOUND": profile["lower_bound"],
        "NDS_UPPER_BOUND": profile["upper_bound"],
        "DIVERGENCE_DETECTED": profile["divergence_detected"],
        "divergent_dimensions": profile["divergent_dimensions"],
        "zero_dimensions": profile["zero_dimensions"],
        "missing_dimension_reasons": profile["missing_dimension_reasons"],
        "technical_failure_dimensions": profile["technical_failure_dimensions"],
        "evidence_insufficient_dimensions": profile["evidence_insufficient_dimensions"],
        "non_comparable_dimensions": profile["non_comparable_dimensions"],
        "partial_contains_technical_failure": profile["partial_contains_technical_failure"],
        "weights": {}, "denominator": None,
        "processing_status": status,
        "failure_codes": failure_codes or [status],
    })
    if extra:
        r.update(extra)
    return r

def base_result(pair_id: str, A: Optional[Article], B: Optional[Article], cfg: Dict[str, Any]) -> Dict[str, Any]:
    def ident(a: Optional[Article]):
        if a is None:
            return None
        return {
            "article_id": a.article_id, "url": a.url, "headline": a.headline, "publisher": a.publisher,
            "publication_date": a.publication_date, "sha256": a.sha256, "extraction_status": a.extraction_status,
            "extraction_error": a.extraction_error, "word_count": word_count(a.body),
        }

    return {
        "pair_id": pair_id, "article_A": ident(A), "article_B": ident(B),
        "reproducibility": {
            "pipeline_version": PIPELINE_VERSION, "scoring_rules_version": SCORING_RULES_VERSION,
            "config_version": cfg["config_version"], "config_hash": config_hash(cfg),
            "task_thresholds_status": cfg.get("task_thresholds_status"),
            "task_thresholds_version": cfg.get("task_thresholds_version"),
            "thresholds_sha256": task_thresholds_sha256(cfg),
            "threshold_validation": provisional_threshold_report(cfg),
            "run_timestamp": utc_now(), "software": software_versions(),
        },
    }


def dims_summary(dims: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    out = {}
    for k, d in dims.items():
        out[k] = {"score": d.get("score"), "scale": "0-4", "status": d.get("status")}
        if d.get("qc_code"):
            out[k]["qc_code"] = d["qc_code"]
        if k == "D2":
            for field_name in ("shared_actor_count", "comparable_actor_count"):
                if field_name in d:
                    out[k][field_name] = d[field_name]
        if d.get("error"):
            out[k]["error"] = d["error"]
        # Explicit availability labels distinguish unavailable comparisons from
        # actual execution errors; neither is silently converted into a score.
        if d.get("status") == STATUS_OK and is_valid_dimension_score(k, d):
            availability = "SCORED"
        elif d.get("status") == STATUS_OK:
            availability = "INVALID_SCORE_RECORD"
        elif d.get("status") == STATUS_NA and d.get("qc_code") == D2_NA_VALID:
            availability = "VALID_NOT_APPLICABLE"
        elif d.get("status") == STATUS_NON_COMPARABLE:
            availability = "NON_COMPARABLE"
        elif d.get("qc_code") == NO_COMPARABLE_PORTRAYAL:
            availability = "INSUFFICIENT_COMPARABLE_EVIDENCE"
        elif k == "D4" and (d.get("extraction") or {}).get("completed") is False:
            availability = "UNRESOLVED_ATTRIBUTIONS"
        elif k == "D3" and ("specific outcome" in str(d.get("error") or "").lower() or "could not be aligned" in str(d.get("error") or "").lower()):
            availability = "INSUFFICIENT_COMPARABLE_EVIDENCE"
        else:
            availability = "FAILED_OR_UNVERIFIED"
        out[k]["availability"] = availability
    return out


class NDSPipeline:
    def __init__(self, cfg: Dict[str, Any], registry: Optional[ModelRegistry] = None, *,
                 allow_provisional: bool = False):
        if cfg["event_alignment"].get("threshold") is None:
            raise ValueError("Event threshold not set; use resolve_event_threshold().")
        validate_task_configuration(cfg, allow_provisional=allow_provisional)
        self.cfg = cfg
        self.registry = registry or ModelRegistry(cfg)
        self.nlp = SharedNLP(cfg, self.registry)

    def score_pair(self, pair_id: str, A: Article, B: Article, evidence_dir: Optional[Path] = None) -> Dict[str, Any]:
        cfg = self.cfg
        if A.failed or B.failed:
            return null_result(pair_id, ARTICLE_EXTRACTION_FAILED, A, B, cfg)
        alignment = calculate_event_similarity(A, B, cfg, self.registry)
        if alignment["failed"]:
            return null_result(pair_id, ALIGNMENT_UNAVAILABLE, A, B, cfg, alignment)
        if alignment["status"] == REJECTED_ALIGNMENT_BELOW_THRESHOLD:
            return null_result(pair_id, REJECTED_ALIGNMENT_BELOW_THRESHOLD, A, B, cfg, alignment)
        eA, eB = self.nlp.process(A), self.nlp.process(B)
        if eA.status != "OK" or eB.status != "OK":
            dims = {k: {"status": f"{k}_SCORING_FAILED", "score": None, "error": "shared NLP failed"} for k in DIMENSION_KEYS}
            return null_result(
                pair_id, DIMENSION_SCORING_FAILED, A, B, cfg, alignment, dims,
                [SHARED_NLP_FAILED] + [f"{k}_SCORING_FAILED" for k in dims],
                {"shared_nlp_errors": {"A": eA.error, "B": eB.error}},
            )
        dims = {
            "D1": score_issue_emphasis(eA, eB, cfg, self.registry),
            "D2": score_actor_portrayal_0_to_4(eA, eB, cfg, self.registry),
            "D3": score_responsibility(eA, eB, cfg, self.registry),
            "D4": score_source_voice(eA, eB, cfg, self.registry),
        }
        evidence = self._evidence_record(pair_id, A, B, alignment, eA, eB, dims)
        ev_name = f"{safe_id(pair_id)}_evidence.json"
        if evidence_dir is not None:
            write_json(evidence_dir / ev_name, evidence)

        composite = calculate_composite(dims, int(cfg["composite"]["nds_decimals"]))
        module_failures = any_required_module_failed(dims)
        n_numeric = composite["available_dimensions"]
        d3_non_comparable = dims["D3"].get("status") == STATUS_NON_COMPARABLE

        # One dimension can establish divergence, but cannot represent the four-dimensional composite.
        if composite["status"] == "DETECTION_ONLY":
            status = NDS_DETECTION_ONLY
            failures = list(module_failures)
            if d3_non_comparable:
                failures.append(D3_NON_COMPARABLE_OUTCOMES)
            r = null_result(pair_id, status, A, B, cfg, alignment, dims, failures, {
                "dimension_level_score": next(iter(composite["scores"].values())),
                "evidence_record": ev_name if evidence_dir else None,
            })
            r.update(composite_public_fields(composite))
            r["NDS_FULL"] = None
            r["NDS_PARTIAL"] = None
            r["final_NDS"] = None
            r["processing_status"] = status
            r["_evidence"] = evidence
            return r

        # Zero valid numeric dimensions: retain detailed reasons; no composite is emitted.
        if composite["status"] == "UNAVAILABLE":
            status = NDS_UNAVAILABLE_NON_COMPARABLE if d3_non_comparable else NDS_UNAVAILABLE_INSUFFICIENT_DIMENSIONS
            failures = list(module_failures)
            if d3_non_comparable:
                failures.append(D3_NON_COMPARABLE_OUTCOMES)
            r = null_result(pair_id, status, A, B, cfg, alignment, dims, failures, {
                "evidence_record": ev_name if evidence_dir else None,
            })
            r.update(composite_public_fields(composite))
            r["NDS_FULL"] = None
            r["NDS_PARTIAL"] = None
            r["final_NDS"] = None
            r["processing_status"] = status
            r["_evidence"] = evidence
            return r

        nds = float(composite["final_NDS"])
        applicable = int(composite["applicable_dimensions"])
        checks = validate_ranges_and_evidence(alignment, dims, nds, applicable, A, B,
                                              int(cfg["composite"]["nds_decimals"]))
        failed_checks = [c for c in checks if not c["passed"]]
        if failed_checks:
            # Keep the candidate out of final_NDS when QC fails, but retain the full audit context.
            r = null_result(pair_id, QC_VALIDATION_FAILED, A, B, cfg, alignment, dims,
                            [c["check"] for c in failed_checks], {
                                "candidate_NDS": nds,
                                "candidate_NDS_type": composite["nds_type"],
                                "qc_checks": checks,
                                "evidence_record": ev_name if evidence_dir else None,
                            })
            r.update(composite_public_fields(composite))
            r["NDS_FULL"] = None
            r["NDS_PARTIAL"] = None
            r["final_NDS"] = None
            r["processing_status"] = QC_VALIDATION_FAILED
            r["_evidence"] = evidence
            return r

        is_full = composite["status"] == "FULL"
        processing_status = SCORING_COMPLETE if is_full else SCORING_COMPLETE_PARTIAL
        failures = list(module_failures)
        if d3_non_comparable:
            failures.append(D3_NON_COMPARABLE_OUTCOMES)
        r = base_result(pair_id, A, B, cfg)
        r.update({
            "event_alignment": alignment,
            "dimensions": dims_summary(dims),
            "applicable_dimensions": applicable,
            "available_dimensions": composite["available_dimensions"],
            "available_dimension_names": composite["available_dimension_names"],
            "missing_dimensions": composite["missing_dimensions"],
            "not_applicable_dimensions": composite["not_applicable_dimensions"],
            "dimension_coverage_percent": composite["dimension_coverage"],
            "applicable_coverage_percent": composite["applicable_coverage"],
            "coverage_pattern": composite["coverage_pattern"],
            "comparison_group": composite["comparison_group"],
            "NDS_TYPE": composite["nds_type"],
            "scoring_type": composite["scoring_type"],
            "NDS_FULL": composite["NDS_FULL"],
            "NDS_PARTIAL": composite["NDS_PARTIAL"],
            "final_NDS": None if failed_checks else nds,
            "NDS_LOWER_BOUND": composite["lower_bound"],
            "NDS_UPPER_BOUND": composite["upper_bound"],
            "DIVERGENCE_DETECTED": composite["divergence_detected"],
            "divergent_dimensions": composite["divergent_dimensions"],
            "zero_dimensions": composite["zero_dimensions"],
            "missing_dimension_reasons": composite["missing_dimension_reasons"],
            "technical_failure_dimensions": composite["technical_failure_dimensions"],
            "evidence_insufficient_dimensions": composite["evidence_insufficient_dimensions"],
            "non_comparable_dimensions": composite["non_comparable_dimensions"],
            "partial_contains_technical_failure": composite["partial_contains_technical_failure"],
            "weights": composite["weights"],
            "denominator": composite["denominator"],
            "processing_status": processing_status if not failed_checks else QC_VALIDATION_FAILED,
            "failure_codes": failures if not failed_checks else [c["check"] for c in failed_checks],
            "qc_checks": checks,
            "evidence_record": ev_name if evidence_dir else None,
            "models": self.registry.loaded_descriptions(),
            "partial_score_note": (
                "Partial NDS is the mean of the available applicable dimensions. Compare directly only within the same comparison_group."
                if not is_full else None
            ),
            "technical_failure_warning": (
                "At least one unmeasured dimension has a technical failure; partial score is exploratory and must be filtered or separately reported."
                if composite["partial_contains_technical_failure"] else None
            ),
        })
        if composite["d2_na"]:
            r["d2_note"] = D2_NA_VALID
        r["_evidence"] = evidence
        return r

    def _evidence_record(self, pair_id, A, B, alignment, eA, eB, dims) -> Dict[str, Any]:
        def ev_summary(ev: Evidence):
            return {
                "stats": ev.stats, "actors": list(ev.actors.values()),
                "attributions": [{k: v for k, v in a.items()} for a in ev.attributions],
                "quotes": ev.quotes,
                "sentences": [
                    {
                        "sentence_id": s.sid, "paragraph_id": s.pid, "field": s.field,
                        "char_start": s.start, "char_end": s.end, "is_lead": s.is_lead, "in_opening": s.in_opening,
                    }
                    for s in ev.sentences
                ],
            }

        return {
            "pair_id": pair_id, "article_A": A.to_record(), "article_B": B.to_record(),
            "event_alignment": alignment, "shared_nlp": {"A": ev_summary(eA), "B": ev_summary(eB)},
            "dimensions": dims, "config": self.cfg, "models": self.registry.loaded_descriptions(),
            "pipeline_version": PIPELINE_VERSION, "scoring_rules_version": SCORING_RULES_VERSION,
            "created": utc_now(),
        }


# --------------------------------------------------------------------------------------
# Runners / output
# --------------------------------------------------------------------------------------

def flatten_result(r: Dict[str, Any]) -> Dict[str, Any]:
    dims = r.get("dimensions") or {}
    ea = r.get("event_alignment") or {}
    A, B = r.get("article_A") or {}, r.get("article_B") or {}
    row = {
        "pair_id": r["pair_id"], "url_A": A.get("url"), "url_B": B.get("url"),
        "publisher_A": A.get("publisher"), "publisher_B": B.get("publisher"),
        "date_A": A.get("publication_date"), "date_B": B.get("publication_date"),
        "sha256_A": A.get("sha256"), "sha256_B": B.get("sha256"),
        "event_similarity": ea.get("similarity"), "event_threshold": ea.get("threshold"),
        "event_status": ea.get("status"),
    }
    for k in DIMENSION_KEYS:
        row[f"{k}_score"] = (dims.get(k) or {}).get("score")
        row[f"{k}_status"] = (dims.get(k) or {}).get("status")
        row[f"{k}_qc_code"] = (dims.get(k) or {}).get("qc_code")
        row[f"{k}_availability"] = (dims.get(k) or {}).get("availability", "NOT_RUN")
        row[f"{k}_error"] = (dims.get(k) or {}).get("error")
    row["D2_shared_actor_count"] = (dims.get("D2") or {}).get("shared_actor_count")
    row["D2_comparable_actor_count"] = (dims.get("D2") or {}).get("comparable_actor_count")
    row.update({
        "applicable_dimensions": r.get("applicable_dimensions"),
        "available_dimensions": r.get("available_dimensions"),
        "available_dimension_names": "+".join(r.get("available_dimension_names") or []),
        "missing_dimensions": "+".join(r.get("missing_dimensions") or []),
        "missing_dimension_reasons": json.dumps(r.get("missing_dimension_reasons") or {}, ensure_ascii=False),
        "not_applicable_dimensions": "+".join(r.get("not_applicable_dimensions") or []),
        "dimension_coverage_percent": r.get("dimension_coverage_percent"),
        "applicable_coverage_percent": r.get("applicable_coverage_percent"),
        "coverage_pattern": r.get("coverage_pattern"),
        "comparison_group": r.get("comparison_group"),
        "NDS_TYPE": r.get("NDS_TYPE"),
        "NDS_FULL": r.get("NDS_FULL"),
        "NDS_PARTIAL": r.get("NDS_PARTIAL"),
        "dimension_level_score": r.get("dimension_level_score"),
        "final_NDS": r.get("final_NDS"),
        "NDS_LOWER_BOUND": r.get("NDS_LOWER_BOUND"),
        "NDS_UPPER_BOUND": r.get("NDS_UPPER_BOUND"),
        "DIVERGENCE_DETECTED": r.get("DIVERGENCE_DETECTED"),
        "divergent_dimensions": "+".join(r.get("divergent_dimensions") or []),
        "zero_dimensions": "+".join(r.get("zero_dimensions") or []),
        "technical_failure_dimensions": "+".join(r.get("technical_failure_dimensions") or []),
        "evidence_insufficient_dimensions": "+".join(r.get("evidence_insufficient_dimensions") or []),
        "non_comparable_dimensions": "+".join(r.get("non_comparable_dimensions") or []),
        "partial_contains_technical_failure": r.get("partial_contains_technical_failure"),
        "applicable_dimension_weights": json.dumps(r.get("weights") or {}, ensure_ascii=False),
        "formula_denominator": r.get("denominator"),
        "processing_status": r.get("processing_status"),
        "failure_codes": ";".join(r.get("failure_codes") or []),
        "evidence_record": r.get("evidence_record"),
        "config_hash": r["reproducibility"]["config_hash"], "pipeline_version": PIPELINE_VERSION,
    })
    return row

def save_outputs(results: List[Dict[str, Any]], out_dir: Path, cfg: Dict[str, Any], registry: ModelRegistry) -> None:
    import pandas as pd  # type: ignore
    out_dir.mkdir(parents=True, exist_ok=True)
    for r in results:
        r.pop("_evidence", None)
        write_json(out_dir / "results" / f"{safe_id(r['pair_id'])}.json", r)
    rows = [flatten_result(r) for r in results]
    df = pd.DataFrame(rows)
    df.to_csv(out_dir / "nds_results.csv", index=False, encoding="utf-8-sig")

    full_count = int(df["NDS_FULL"].notna().sum()) if "NDS_FULL" in df else 0
    partial_count = int(df["NDS_PARTIAL"].notna().sum()) if "NDS_PARTIAL" in df else 0
    total_count = len(results)
    status_counts = df["processing_status"].value_counts().to_dict()
    nds_type_counts = df["NDS_TYPE"].value_counts(dropna=False).to_dict()
    comparison_groups = df["comparison_group"].fillna("UNAVAILABLE").value_counts().to_dict()
    coverage_summary = {
        "total_pairs": total_count,
        "full_nds_pairs": full_count,
        "partial_nds_pairs": partial_count,
        "partial_3d_pairs": int((df["NDS_TYPE"] == "PARTIAL_3D").sum()),
        "partial_2d_pairs": int((df["NDS_TYPE"] == "PARTIAL_2D").sum()),
        "detection_only_pairs": int((df["NDS_TYPE"] == "DETECTION_ONLY").sum()),
        "unavailable_pairs": int((df["NDS_TYPE"] == "UNAVAILABLE").sum()),
        "any_composite_pairs": int(df["final_NDS"].notna().sum()),
        # Backward-compatible aggregate aliases; 'coverage' now means any 2D/3D/4D composite.
        "scored_pairs": int(df["final_NDS"].notna().sum()),
        "coverage": (int(df["final_NDS"].notna().sum()) / total_count) if total_count else 0.0,
        "full_scored_pairs": full_count,
        "partial_scored_pairs": partial_count,
        "full_coverage": (full_count / total_count) if total_count else 0.0,
        "any_composite_coverage": (int(df["final_NDS"].notna().sum()) / total_count) if total_count else 0.0,
        "partial_contains_technical_failure": int(df["partial_contains_technical_failure"].fillna(False).astype(bool).sum()),
        "processing_status": status_counts,
        "nds_type": nds_type_counts,
        "comparison_groups": comparison_groups,
        "dimension_availability": {k: df[k + "_availability"].value_counts().to_dict()
                                   for k in DIMENSION_KEYS},
        "comparison_warning": "Compare partial NDS values only within identical comparison_group patterns, including the D2_NA distinction. Full and partial scores are different measurement coverage classes.",
        "technical_warning": "Partial composites with technical_failure_dimensions are diagnostic/exploratory and must be separately filtered in research analysis.",
        "note": "No missing dimension is imputed. Valid numerical zero remains a scored dimension. D2 genuine N/A uses the existing 3-dimension denominator.",
    }
    write_json(out_dir / "coverage_report.json", coverage_summary)
    try:
        with pd.ExcelWriter(out_dir / "nds_results.xlsx") as xw:
            df.to_excel(xw, sheet_name="results", index=False)
            pd.DataFrame(df["processing_status"].value_counts().rename_axis("processing_status").reset_index(name="pairs")).to_excel(
                xw, sheet_name="status_counts", index=False
            )
            pd.DataFrame([{"metric": k, "value": json.dumps(v) if isinstance(v, (dict, list)) else v}
                          for k, v in coverage_summary.items()]).to_excel(xw, sheet_name="coverage_summary", index=False)
            pd.DataFrame([{"comparison_group": k, "pairs": v} for k, v in comparison_groups.items()]).to_excel(
                xw, sheet_name="comparison_groups", index=False
            )
    except Exception as exc:
        LOG.warning("Excel output skipped: %s", exc)
    write_json(out_dir / "run_manifest.json", {
        "pipeline_version": PIPELINE_VERSION, "scoring_rules_version": SCORING_RULES_VERSION,
        "config": cfg, "config_hash": config_hash(cfg), "models": registry.loaded_descriptions(),
        "scoring_config_sha256": scoring_config_sha256(cfg),
        "pipeline_source_sha256": pipeline_source_sha256(),
        "software": software_versions(), "pairs": len(results), "created": utc_now(),
        "composite_policy": cfg.get("composite"),
        "coverage_summary": coverage_summary,
    })

def _raw_cell(row, col: Optional[str]) -> str:
    if col is None:
        return ""
    v = row.get(col, "")
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return ""
    return str(v)


def text_with_parts(row, base_col: Optional[str]) -> str:
    if base_col is None:
        return ""
    rx = re.compile(rf"^{re.escape(str(base_col))}_part_(\d+)$")
    parts = sorted((int(m.group(1)), c) for c in row.index if (m := rx.match(str(c))))
    return "".join([_raw_cell(row, base_col)] + [_raw_cell(row, c) for _, c in parts]).strip()


def articles_from_row(row, cols, idx: int, cfg: Dict[str, Any], fetch_missing: bool) -> Tuple[str, Article, Article]:
    pid = _cell(row, cols["pair_id"]) or f"PAIR_{idx + 1:04d}"
    arts = []
    for side, u, t, h, o, d, st in (
        ("A", "url_a", "text_a", "title_a", "outlet_a", "date_a", "status_a"),
        ("B", "url_b", "text_b", "title_b", "outlet_b", "date_b", "status_b"),
    ):
        url, text = _cell(row, cols[u]), text_with_parts(row, cols[t])
        status = _cell(row, cols[st]).lower()
        pair_status = _cell(row, cols.get("status_pair")).lower()
        # A pair-level needs_review flag means at least one side needs attention; it must
        # not invalidate the other side when per-article extraction statuses are available.
        has_individual_status = cols.get("status_a") is not None and cols.get("status_b") is not None
        if pair_status not in OK_STATUS_VALUES and not has_individual_status:
            status = f"pair_extraction_status={pair_status}"

        if status not in OK_STATUS_VALUES:
            if url and fetch_missing:
                # Retry only this failed/missing article, not its successfully extracted mate.
                a = fetch_article(url, side, f"{pid}_{side}", cfg)
                if not a.headline and _cell(row, cols[h]):
                    a.headline = re.sub(r"\s+", " ", normalise_text(_cell(row, cols[h]), cfg)).strip()
                    a.sha256 = sha256_text(canonical_json({"headline": a.headline, "body": a.body}))
                a.publisher = a.publisher or _cell(row, cols[o])
                a.publication_date = a.publication_date or _cell(row, cols[d])
                arts.append(a)
            else:
                arts.append(freeze_article(
                    side, f"{pid}_{side}", _cell(row, cols[h]), text, cfg, url=url,
                    extraction_status="FAILED", extraction_error=f"input extraction status '{status}'",
                ))
        elif text:
            candidate = freeze_article(
                side, f"{pid}_{side}", _cell(row, cols[h]), text, cfg, url=url,
                publisher=_cell(row, cols[o]), publication_date=_cell(row, cols[d]), source_mode="frozen_text",
            )
            if candidate.failed and url and fetch_missing:
                retry = fetch_article(url, side, f"{pid}_{side}", cfg)
                if not retry.failed:
                    candidate = retry
                else:
                    candidate.extraction_error += "; retry: " + retry.extraction_error
            arts.append(candidate)
        elif url and fetch_missing:
            a = fetch_article(url, side, f"{pid}_{side}", cfg)
            if not a.headline and _cell(row, cols[h]):
                a.headline = re.sub(r"\s+", " ", normalise_text(_cell(row, cols[h]), cfg)).strip()
                a.sha256 = sha256_text(canonical_json({"headline": a.headline, "body": a.body}))
            a.publisher = a.publisher or _cell(row, cols[o])
            a.publication_date = a.publication_date or _cell(row, cols[d])
            arts.append(a)
        else:
            arts.append(freeze_article(
                side, f"{pid}_{side}", "", "", cfg, url=url, extraction_status="FAILED",
                extraction_error="no article text and fetching disabled",
            ))
    return pid, arts[0], arts[1]


def build_config(config_path: Optional[str]) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if config_path:
        cfg = deep_merge(cfg, json.loads(Path(config_path).read_text(encoding="utf-8")))
    return cfg


def preflight_models(cfg: Dict[str, Any], registry: ModelRegistry) -> None:
    """Fail once, before processing the dataset, rather than repeat a dependency error."""
    import importlib.util
    packages = ["torch", "transformers", "sentence_transformers", "spacy", "nltk",
                "scipy", "pandas", "openpyxl", "sentencepiece"]
    if cfg["shared_nlp"].get("fastcoref_enabled", True):
        packages.append("fastcoref")
    missing = [p for p in packages if importlib.util.find_spec(p) is None]
    if missing:
        raise RuntimeError("Missing required packages: " + ", ".join(missing)
                           + ". Install requirements.txt before scoring.")
    registry.spacy()
    LexicalTyper(int(cfg["shared_nlp"].get("wordnet_senses_considered", 3)))
    registry.event_encoder()
    registry.similarity_encoder()
    registry.absa()
    registry.nli()
    if cfg["shared_nlp"].get("fastcoref_enabled", True):
        adapter = registry.coref()
        if adapter is None:
            key = f"coref::{cfg['shared_nlp']['fastcoref_model']}::error"
            raise RuntimeError("FastCoref failed to load: " + str(registry._cache.get(key))
                               + ". Repair the environment before scoring.")
        # Exercise the API, not just the import. An empty cluster list is legitimate.
        adapter.predict_clusters("A journalist spoke. She gave an update.",
                                 int(cfg["shared_nlp"]["fastcoref_max_tokens_in_batch"]))
    LOG.info("Model preflight passed on %s", registry.device)


def run_score(args) -> int:
    allow_provisional = bool(getattr(args, "allow_provisional", False))
    cfg = resolve_event_threshold(
        build_config(args.config), getattr(args, "threshold_json", None),
        getattr(args, "event_threshold", None), allow_unpinned_model=allow_provisional,
    )
    validate_task_configuration(cfg, allow_provisional=allow_provisional)
    if getattr(args, "event_threshold", None) is not None and not allow_provisional:
        raise ValueError("--event-threshold is a sensitivity override; add --allow-provisional for non-production runs.")
    LOG.info("Event threshold %.4f (%s)", cfg["event_alignment"]["threshold"], cfg["event_alignment"]["threshold_source"])
    if allow_provisional:
        LOG.warning("Running with provisional/sensitivity settings; do not treat outputs as production NDS results.")
    registry = ModelRegistry(cfg)
    preflight_models(cfg, registry)
    pipe = NDSPipeline(cfg, registry, allow_provisional=allow_provisional)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    evdir = out / "evidence"
    artdir = out / "articles"
    results: List[Dict[str, Any]] = []
    jobs: List[Tuple[str, Article, Article]] = []
    if args.dataset:
        df = load_tables(args.dataset)
        cols = resolve_columns(df)
        LOG.info("Columns resolved: %s", {k: v for k, v in cols.items() if v})
        for i, row in df.iterrows():
            jobs.append(articles_from_row(row, cols, i, cfg, args.fetch_missing))
    elif args.url_a and args.url_b:
        pid = args.pair_id or "PAIR_001"
        jobs.append((pid, fetch_article(args.url_a, "A", f"{pid}_A", cfg), fetch_article(args.url_b, "B", f"{pid}_B", cfg)))
    elif args.text_a and args.text_b:
        pid = args.pair_id or "PAIR_001"
        A = freeze_article(
            "A", f"{pid}_A", args.headline_a or "", Path(args.text_a).read_text(encoding="utf-8"), cfg,
            url=args.url_a or "", publisher=args.publisher_a or "", source_mode="frozen_text",
        )
        B = freeze_article(
            "B", f"{pid}_B", args.headline_b or "", Path(args.text_b).read_text(encoding="utf-8"), cfg,
            url=args.url_b or "", publisher=args.publisher_b or "", source_mode="frozen_text",
        )
        jobs.append((pid, A, B))
    else:
        raise SystemExit("Provide --dataset, or --url-a/--url-b, or --text-a/--text-b.")
    for n, (pid, A, B) in enumerate(jobs, 1):
        write_json(artdir / f"{safe_id(pid)}_A.json", A.to_record())
        write_json(artdir / f"{safe_id(pid)}_B.json", B.to_record())
        try:
            r = pipe.score_pair(pid, A, B, evdir)
        except Exception as exc:
            r = null_result(
                pid, DIMENSION_SCORING_FAILED, A, B, cfg, failure_codes=["UNHANDLED_EXCEPTION"],
                extra={"error": f"{type(exc).__name__}: {exc}"},
            )
        results.append(r)
        LOG.info("[%d/%d] %s -> %s type=%s NDS=%s coverage=%s%%", n, len(jobs), pid,
                 r["processing_status"], r.get("NDS_TYPE"), r.get("final_NDS"),
                 r.get("dimension_coverage_percent"))
    save_outputs(results, out, cfg, registry)
    if len(results) == 1:
        print(json.dumps(
            {k: v for k, v in results[0].items() if k not in {"qc_checks", "models", "reproducibility"}},
            indent=2, ensure_ascii=False, default=json_default,
        ))
    print(f"\nOutputs written to {out.resolve()}")
    return 0


DEMO_A = {
    "headline": "Factory fire kills 12 workers as locked exits trapped staff, survivors say",
    "body": """Twelve workers died and dozens were injured when a fire swept through a garment factory in Ashulia on Tuesday night, officials said.

Survivors said the emergency exits on the third floor were locked and that supervisors told workers to keep working after smoke appeared. "We were screaming but the gate was locked," said Rahima Begum, a sewing operator who escaped through a window.

Fire service officials said the blaze was caused by an electrical short circuit on the ground floor. The fire spread quickly because fabric was stored in the stairwell, they said.

Labour rights groups blamed the factory owners for ignoring repeated safety warnings. "The owners failed to fix the exits despite three inspection notices," said Kalpona Akter of the Bangladesh Centre for Worker Solidarity.

The factory management denied responsibility for the deaths and said all exits were open at the time of the fire.

Police said a case has been filed and an investigation is under way. Families of the victims gathered outside Dhaka Medical College Hospital, demanding compensation.""",
}
DEMO_B = {
    "headline": "Export orders at risk after Ashulia factory blaze, owners warn",
    "body": """A fire at a garment factory in Ashulia on Tuesday has disrupted production and put export orders worth millions of dollars at risk, the factory's owners said on Wednesday.

At least 12 workers were killed in the fire, which fire service officials said was caused by an electrical short circuit.

The factory management said the exits were open and that workers were evacuated according to safety protocols. "We followed every safety rule and our exits were never locked," said managing director Shafiqul Islam.

Industry leaders warned that the incident could hurt buyer confidence at a sensitive time for the sector. "Buyers will ask hard questions and some orders may move to other countries," said Faruque Hassan, a former president of the BGMEA.

The commerce ministry said it would review compliance at the factory. Police said an investigation is under way.""",
}


def run_demo(args) -> int:
    d = Path(args.out)
    d.mkdir(parents=True, exist_ok=True)
    (d / "demo_A.txt").write_text(DEMO_A["body"], encoding="utf-8")
    (d / "demo_B.txt").write_text(DEMO_B["body"], encoding="utf-8")
    demo_threshold = args.event_threshold
    if args.threshold_json is None and demo_threshold is None:
        demo_threshold = 0.68
    ns = argparse.Namespace(
        threshold_json=args.threshold_json, event_threshold=demo_threshold,
        allow_provisional=True, config=args.config, out=str(d),
        dataset=None, url_a=None, url_b=None,
        text_a=str(d / "demo_A.txt"), text_b=str(d / "demo_B.txt"),
        headline_a=DEMO_A["headline"], headline_b=DEMO_B["headline"],
        publisher_a="Demo Outlet A", publisher_b="Demo Outlet B",
        pair_id="DEMO_001", fetch_missing=False,
    )
    return run_score(ns)


# --------------------------------------------------------------------------------------
# Self-test
# --------------------------------------------------------------------------------------

def run_self_test() -> int:
    passed, failed = 0, []

    def t(name: str, cond: bool):
        nonlocal passed
        if cond:
            passed += 1
        else:
            failed.append(name)

    # Test the new evidence recovery without model downloads by supplying a known
    # coreference cluster. The model's real predictions require separate evaluation.
    body = "The court issued its ruling. It dismissed the case."
    art = Article(side="A", article_id="COREF_TEST", body=body)
    a = Sent("P1.S1", "P1", "body", 0, None, 0, 28, body[:28], 0, 0, False, True, True)
    start = body.index("It dismissed")
    b = Sent("P1.S2", "P1", "body", 0, None, start, len(body), body[start:], 1, 0, False, False, True)
    ev = Evidence("A", art, sentences=[a, b],
                  actors={"ORG:court": {"type": "ORG"}},
                  mentions=[{"sid": a.sid, "actor_id": "ORG:court", "char_start": 0, "char_end": 9}])
    ev.stats["d4_fastcoref"] = {"status": "OK", "clusters": [{"cluster_id": "FC1", "mentions": [
        {"char_start": 0, "char_end": 9}, {"char_start": start, "char_end": start + 2}]}]}
    claim = {"sid": b.sid, "outcome": "It dismissed the case", "evidence_spans": []}
    t("D3 coreference repair retains exact antecedent evidence",
      recover_referential_outcome(ev, claim) and claim["outcome"] == "The court dismissed the case"
      and claim["evidence_spans"][0]["text"] == "The court")
    ev.stats["d4_fastcoref"]["clusters"].append(copy.deepcopy(ev.stats["d4_fastcoref"]["clusters"][0]))
    t("D3 ambiguous cluster is not used", not recover_referential_outcome(
        ev, {"sid": b.sid, "outcome": "It dismissed the case"}))
    t("D2 unscorable portrayal is not treated as valid N/A",
      dims_summary({"D2": {"status": D2_SCORING_FAILED, "qc_code": NO_COMPARABLE_PORTRAYAL}})["D2"]["availability"]
      == "INSUFFICIENT_COMPARABLE_EVIDENCE")
    t("D2 context-bound hardship description vocabulary is included",
      "grapple" in INTRANSITIVE_STATUS_VERBS and "difficulty" in ACTOR_SITUATION_NOUNS)
    t("D1 default embedding_input is representation", DEFAULT_CONFIG["D1"]["embedding_input"] == "representation")
    t("D2 default partial_actor_policy is score_comparable_actors",
      DEFAULT_CONFIG["D2"]["partial_actor_policy"] == "score_comparable_actors")
    t("D4 category taxonomy is audit-only by default (no hard veto)",
      DEFAULT_CONFIG["D4"]["use_role_category_compatibility_check"] is False
      and DEFAULT_CONFIG["D4"]["role_category_mode"] == "audit_only")
    t("NDS all four = 47.50", compute_nds(3, 1.60, 2, 1, False) == (47.5, 4))
    t("NDS D2 N/A = 50.00", compute_nds(2, None, 3, 1, True) == (50.0, 3))
    d2, diffs = d2_formula({"a1": 0.60, "a2": 0.20}, {"a1": -0.40, "a2": 0.60})
    t("D2 worked example = 1.40", abs(d2 - 1.40) < 1e-9 and abs(diffs["a1"] - 1.0) < 1e-9)

    # D4 multi-dominant set matching test
    def S(p):
        return {"prominence": p}

    t("D4 two swapped dominant sources matching = 0", d4_anchor([S("dominant"), S("dominant")], [S("dominant"), S("dominant")], [(0, 1, 0.9), (1, 0, 0.9)])[0] == 0)
    t("D4 disjoint dominant + supporting overlap = 2", d4_anchor([S("dominant"), S("supporting")], [S("dominant"), S("supporting")], [(1, 1, 0.8)])[0] == 2)
    t("D4 disjoint dominant + passing overlap = 3", d4_anchor([S("dominant"), S("passing")], [S("dominant"), S("passing")], [(1, 1, 0.8)])[0] == 3)
    t("D4 disjoint dominant, no overlap = 4", d4_anchor([S("dominant")], [S("dominant")], [])[0] == 4)

    # Verified-absence enforcement for D4 zero
    try:
        d4_anchor([], [], [])
        t("D4 unverified empty-source absence raises", False)
    except ModuleFailure:
        t("D4 unverified empty-source absence raises", True)
    t("D4 verified empty-source absence = 0", d4_anchor(
        [], [], [],
        {"A_cites_no_sources": True, "B_cites_no_sources": True, "extraction_completed_both": True},
    )[0] == 0)

    # D1 contextual issue-match check
    t("D1 single shared keyword is not context-compatible", not issues_contextually_compatible(
        {"context_lemmas": ["police", "investigate", "collision"], "proper_terms": []},
        {"context_lemmas": ["police", "raise", "revenue"], "proper_terms": []},
        DEFAULT_CONFIG["D1"],
    ))
    t("D1 shared named entity is context-compatible", issues_contextually_compatible(
        {"context_lemmas": ["police", "investigate", "collision"], "proper_terms": ["kenya"]},
        {"context_lemmas": ["officer", "probe", "crash"], "proper_terms": ["kenya"]},
        DEFAULT_CONFIG["D1"],
    ))

    # D2 identity support: names and roles alone are not identity (Plan Section 6.2 Step 2)
    c2 = DEFAULT_CONFIG["D2"]
    pa = {"event_terms": ["bridge", "collapse", "rescue", "worker"], "role_terms": ["engineer"],
          "role_category": "experts", "n_context_sentences": 2}
    t("D2 identity accepted when role/event context supports the name",
      _identity_support(pa, dict(pa), "strong", c2)["accepted"] is True)
    t("D2 identical strong name without shared event context is rejected",
      _identity_support(pa, {"event_terms": ["market", "price", "trade", "bond"],
                             "role_terms": ["engineer"], "role_category": "experts",
                             "n_context_sentences": 2}, "strong", c2)["accepted"] is False)
    t("D2 shared role alone does not establish identity",
      _identity_support(pa, {"event_terms": ["election", "vote", "party", "ballot"],
                             "role_terms": ["engineer"], "role_category": "experts",
                             "n_context_sentences": 2}, "weak", c2)["accepted"] is False)

    # D2 role-category conflicts must not be accepted solely because event terms overlap.
    pa_conflict = {"event_terms": ["bridge", "collapse", "rescue", "worker"],
                   "role_terms": ["engineer"], "role_category": "experts", "n_context_sentences": 2}
    pb_conflict = {"event_terms": ["bridge", "collapse", "rescue", "worker"],
                   "role_terms": ["politician"], "role_category": "politics", "n_context_sentences": 2}
    t("D2 known role-category conflict is rejected despite shared event terms",
      _identity_support(pa_conflict, pb_conflict, "strong", c2)["accepted"] is False)

    # D2 portrayal validation: incidental mentions are not characterization
    t("D2 portrayal rejects a span with no characterizing signal",
      _portrayal_decision([], "reporting_verb_subject_only", c2)["accepted"] is False)
    t("D2 portrayal accepts a copular characterization",
      _portrayal_decision(["copular_or_complement_description"], "no_characterizing_predicate", c2)["accepted"] is True)
    t("D2 victim/fate descriptions count as actor portrayal",
      "kill" in EVALUATIVE_VERBS and "die" in INTRANSITIVE_STATUS_VERBS
      and "resign" in INTRANSITIVE_STATUS_VERBS)

    # D4 one-sided scoring must not proceed on unclosed attribution accounting
    try:
        d4_anchor([S("dominant")], [], [], {"accounting_B": {"completed": False}})
        t("D4 one-sided score requires closed accounting", False)
    except ModuleFailure:
        t("D4 one-sided score requires closed accounting", True)

    # Provisional task thresholds are versioned and their frozen block is hashed
    prov = provisional_threshold_report(DEFAULT_CONFIG)
    t("Task thresholds are reported as provisional and hashed",
      prov["validation_required"] is True
      and re.fullmatch(r"[0-9a-f]{64}", prov["thresholds_sha256"]) is not None)
    cfg_alt = copy.deepcopy(DEFAULT_CONFIG)
    cfg_alt["D4"]["role_match_threshold"] = 0.55
    t("Frozen threshold hash covers D1-D4 operational parameters",
      task_thresholds_sha256(cfg_alt) != task_thresholds_sha256(DEFAULT_CONFIG))

    # D3 secondary unrelated outcome does not inflate score 0
    def G(i, p, outcome="worker deaths"):
        return {"group_index": i, "prominence": p, "cause": f"c{i}", "rank": i, "outcome": outcome, "outcomes": [outcome]}

    eqr = {"relation": "equivalent", "verified_incompatible": False}
    t("D3 unrelated secondary claim does not inflate score 0",
      d3_anchor([G(0, "dominant"), G(1, "substantive", "export losses")], [G(0, "dominant")], {(0, 0): eqr})[0] == 0)

    # Regression tests for the audit findings. No model downloads needed.
    matrix = np.array([[0.80, 0.91], [0.91, 0.56]])
    primary, edges = primary_first_issue_assignment(matrix, matrix >= 0.55, 0, 0)
    t("D1 global assignment cannot displace a qualifying primary pair",
      primary and [(i, j) for i, j, _ in edges] == [(0, 0), (1, 1)])
    matrix = np.array([[1.0, 0.51, 0], [0, 1.0, 0.51], [0.51, 0, 0]])
    edges = max_weight_assignment(matrix, matrix >= 0.50)
    t("D4 maximizes total similarity, not the number of matches",
      len(edges) == 2 and sum(sim for _, _, sim in edges) == 2.0)
    issues = [
        {"issue_index": 0, "in_headline": True, "in_lead": True, "opening_spans": 1,
         "first_order": 0, "n_sentences": 1, "n_paragraphs": 0},
        {"issue_index": 1, "in_headline": False, "in_lead": False, "opening_spans": 0,
         "first_order": 1, "n_sentences": 1, "n_paragraphs": 1, "longest_body_issue_span_words": 25},
    ]
    classify_issue_prominence(issues, DEFAULT_CONFIG["D1"])
    t("D1 a developed single issue span may be substantive", issues[1]["prominence"] == "substantive")

    from types import SimpleNamespace
    toy_article = Article("A", "TEST", headline="Bridge reopens",
                          body="The embattled minister said teams would continue.")
    toy_ev = Evidence("A", toy_article)
    toy_sent = SimpleNamespace(sid="A1", field="body", base=0, quote_ranges=[],
                               span=SimpleNamespace(doc=[SimpleNamespace(idx=4, text="embattled")]))
    toy_ev.attributions = [{"attribution_id": "A-ATT1", "cue_ids": ["one"], "type": "indirect", "sid": "A1",
                           "speaker_char_start": 4, "speaker_char_end": 22, "speaker_identity": "MINISTER",
                           "content_char_start": 28, "content_char_end": 48}]
    t("D2 portrayal can be narrator-authored even when the actor is a speaker",
      portrayal_provenance(toy_ev, toy_sent, {"char_start": 14, "char_end": 22}, 0)["provenance"] == "narrator")
    # Multi-paragraph quotation continuation is only accepted when the next paragraph
    # explicitly opens with a quote marker after an unmatched prior paragraph.
    quote_article = Article("A", "QUOTE", body="First quoted paragraph.\n\nSecond quoted paragraph.")
    quote_article.paragraphs = [
        {"paragraph_id": "P1", "char_start": 0, "text": 'First quoted paragraph.'},
        {"paragraph_id": "P2", "char_start": 26, "text": '"Second quoted paragraph."'},
    ]
    quote_ev = Evidence("A", quote_article)
    quote_ev.quotes = [
        {"field": "body", "paragraph_id": "P1", "char_start": 0, "char_end": 23, "unclosed": True, "text": '"First quoted paragraph.', "words": 3},
        {"field": "body", "paragraph_id": "P2", "char_start": 26, "char_end": 52, "unclosed": False, "text": '"Second quoted paragraph."', "words": 3},
    ]
    mark_multparagraph_quote_continuations(quote_ev)
    t("D4 recognizes explicit multi-paragraph quote continuation",
      quote_ev.quotes[0]["unclosed"] is False and quote_ev.quotes[1].get("continuation") is True
      and quote_ev.quotes[1].get("continuation_of_char_start") == 0)

    t("D3 pronoun-only outcome is underspecified", outcome_is_specific("they") is False)
    t("D3 actor-only outcome is underspecified", outcome_is_specific("shareholders") is False)
    t("D3 specific event outcome remains usable", outcome_is_specific("worker deaths") is True)

    toy_ev.stats["attribution_cues"] = {"one": {"kind": "reporting"}, "two": {"kind": "quote"}}
    coverage = d4_extraction_status(toy_ev, [{"attribution_ids": ["A-ATT1"]}])
    t("D4 flags an unresolved second cue even when the first is resolved",
      not coverage["completed"] and coverage["unresolved_cues"] == 1)
    toy_ev.stats["attribution_cues"] = {"one": {"kind": "reporting"},
                                        "two": {"kind": "reporting", "exclusion_reason": "non_attribution_use"}}
    excluded_coverage = d4_extraction_status(toy_ev, [{"attribution_ids": ["A-ATT1"]}])
    t("D4 explicit cue exclusion closes accounting without counting it unresolved",
      excluded_coverage["completed"] is True and excluded_coverage["unresolved_cues"] == 0)
    toy_ev.stats["attribution_cues"].pop("two")
    toy_ev.stats["d4_ineligible_attributions"] = [{"attribution_id": "A-ATT1", "unresolved": True,
                                                 "reason": "speaker_unresolved"}]
    t("D4 an unidentified speaker does not verify source absence",
      not d4_extraction_status(toy_ev, [])["completed"])

    t("D4 weak contribution similarity cannot be rescued by similar job titles",
      not role_context_check({"contribution_excerpt": "bridge inspection"},
                             {"contribution_excerpt": "passenger delays"}, .15, DEFAULT_CONFIG["D4"])["passed"])
    neutral_nli = {"neutral": .98, "entailment": .01, "contradiction": .01}
    cause_a = {"stance": "asserted", "sentence_text": "Fatigue also contributed to the collision."}
    cause_b = {"stance": "asserted", "sentence_text": "Poor maintenance caused the collision."}
    relation = classify_claim_relation(cause_a, cause_b, False, False, neutral_nli, neutral_nli,
                                       DEFAULT_CONFIG["D3"], False, False)
    t("D3 explicit co-cause evidence can support compatibility without entailment",
      relation["relation"] == "compatible_materially_different")
    try:
        d3_anchor([G(0, "dominant", "worker deaths")], [G(0, "dominant", "export losses")], {},
                  distinct_primary_outcomes=True)
        t("D3 clearly distinct primary outcomes are non-comparable, not scored 3 or 4", False)
    except NonComparableOutcomes:
        t("D3 clearly distinct primary outcomes are non-comparable, not scored 3 or 4", True)
    t("D3 non-comparable outcomes are reported separately and are not a module failure",
      any_required_module_failed({"D3": {"status": STATUS_NON_COMPARABLE, "qc_code": D3_NON_COMPARABLE_OUTCOMES}}) == [])
    t("D3 non-comparable status with a different QC code is still a failure",
      any_required_module_failed({"D3": {"status": STATUS_NON_COMPARABLE, "qc_code": "OTHER"}}) != [])
    t("D3 a failed module is still a failure alongside a non-comparable one",
      any_required_module_failed({"D3": {"status": STATUS_NON_COMPARABLE, "qc_code": D3_NON_COMPARABLE_OUTCOMES},
                                  "D4": {"status": "D4_SCORING_FAILED", "qc_code": "X"}}) != [])
    try:
        d3_anchor([G(0, "dominant")], [G(0, "dominant")], {})
        t("D3 unresolved outcomes are not assigned a score", False)
    except ModuleFailure:
        t("D3 unresolved outcomes are not assigned a score", True)
    blame, cleared = {"stance": "asserted"}, {"stance": "exonerated"}
    contradiction_nli = {"entailment": .01, "neutral": .01, "contradiction": .98}
    rel4 = classify_claim_relation(blame, cleared, False, True, contradiction_nli, contradiction_nli,
                                   DEFAULT_CONFIG["D3"], False, False, score4_same_outcome_supported=False)
    t("D3 strong NLI cannot substitute for same-outcome confirmation", not rel4["verified_incompatible"])
    span = {"article": "A", "field": "headline", "char_start": 0, "char_end": 6, "text": "Bridge"}
    t("QC accepts an exact frozen-text slice and rejects incorrect offsets",
      evidence_span_matches(span, {"A": toy_article})
      and not evidence_span_matches({**span, "char_start": 1}, {"A": toy_article}))
    c_policy = copy.deepcopy(DEFAULT_CONFIG)
    c_policy["D2"]["mask_quoted_text_in_narrator_spans"] = False
    t("Release fingerprint changes when portrayal evidence policy changes",
      scoring_config_sha256(c_policy) != scoring_config_sha256(DEFAULT_CONFIG))

    # Constructor enforces provisional check directly
    cfg_prov = copy.deepcopy(DEFAULT_CONFIG)
    cfg_prov["event_alignment"]["threshold"] = 0.68
    try:
        NDSPipeline(cfg_prov, allow_provisional=False)
        t("NDSPipeline constructor blocks provisional config", False)
    except ValueError:
        t("NDSPipeline constructor blocks provisional config", True)


    # ---- v1.6.0 regression tests built from real examples in the 200-pair dataset (spaCy only) ----
    t("D3 real outcome: discourse marker removed, consequence kept",
      clean_outcome("But the transfer of $20 million to Sri Lanka failed")["consequence"]
      == "the transfer of $20 million to Sri Lanka failed")
    t("D3 real outcome: reporting clause is removed and recorded, not discarded",
      any(r["kind"] == "reporting_clause" for r in
          clean_outcome("Nurul Amin, another former chairman of the ABB, pointed out that")["removed"]))
    t("D3 real outcome: depreciation outcome is specific",
      outcome_is_specific("a depreciation of the local currency by 45 poisha per dollar") is True)
    for bad in ("This change", "This change is", "to submit it in court on Monday", "this development",
                "Dhaka", "the crisis", "This situation has emerged",
                "the current crisis in foreign currency reserves, and"):
        t(f"D3 real non-specific outcome rejected: {bad!r}", outcome_is_specific(bad) is False)

    try:
        import spacy as _spacy
        _spacy.load("en_core_web_sm")
        _spacy_ok = True
    except Exception:
        _spacy_ok = False
    if not _spacy_ok:
        print("Self-test: spaCy en_core_web_sm unavailable; skipped the D4 real-example regression tests")
    else:
        _cfg = copy.deepcopy(DEFAULT_CONFIG)
        _nlp = SharedNLP(_cfg, ModelRegistry(_cfg))

        def _ev(aid: str, head: str, body: str) -> "Evidence":
            art = freeze_article("A", aid, head, body, _cfg)
            art.extraction_status = "OK"
            return _nlp.process(art)

        def _att(ev, pid=None, typ=None):
            return [a for a in ev.attributions if (pid is None or a["paragraph_id"] == pid)
                    and (typ is None or a["type"] == typ)]

        def _excl(ev):
            return [c.get("exclusion_reason") for c in (ev.stats.get("attribution_cues") or {}).values()
                    if c.get("exclusion_reason")]

        def _unreg(ev):
            return {v["verb"] for v in ev.stats.get("d4_unregistered_candidate_verbs", [])}

        # RUPAK_003_B: "It had said ..." must resolve to the organisation, not to a stray noun
        ev = _ev("RUPAK_003_B", "Bangladesh Bank steps in as the taka weakens",
                 "The two-day intervention has led to a depreciation of the local currency by 45 poisha per dollar, "
                 "marking the weakest level of the taka in the past one-and-a-half months.\n\n"
                 "The move comes barely a week after Bangladesh Bank claimed in an Apr 8 statement that the country's "
                 "import and external payment situation was \"normal\", with no pressure on the exchange rate.\n\n"
                 "It had said import payments and external debt servicing were continuing in a \"regular and planned manner\".\n\n"
                 "It noted that $1.37 billion had been paid under the ACU bill in March.")
        r003 = {a["paragraph_id"]: a for a in ev.attributions}
        t("D4 RUPAK_003_B: 'It had said' resolves to Bangladesh Bank (ORG)",
          r003.get("P3", {}).get("speaker_identity") == "ORG:bangladesh_bank" and r003["P3"]["speaker_eligible"] is True)
        t("D4 RUPAK_003_B: 'It noted' resolves to Bangladesh Bank (ORG)",
          r003.get("P4", {}).get("speaker_identity") == "ORG:bangladesh_bank")
        t("D4 RUPAK_003_B: 'continuing' inside the said-clause is not an attribution cue",
          "continuing" in _unreg(ev) and len(_att(ev, "P3")) == 1)

        # RUPAK_021_B: single-token name typed ORG by spaCy is aliased to the unique multiword PERSON
        ev = _ev("RUPAK_021_B", "Bank mergers alone won't resolve ongoing crisis",
                 "Merging weak banks with other lenders alone will not resolve the ongoing crisis in the banking sector, "
                 "said Syed Mahbubur Rahman, managing director and chief executive officer of Mutual Trust Bank.\n\n"
                 "The full extent of this sector's financial distress has yet to emerge, he said.\n\n"
                 "Mahbubur said implementing International Financial Reporting Standard (IFRS) 9 could provide a clearer "
                 "picture of banks' credit risks.\n\n"
                 "\"There is no such thing as giving Tk50,000 crore today and fixing a bank tomorrow,\" he said.")
        r021 = _att(ev, "P4", "direct")
        t("D4 RUPAK_021_B: 'he said' resolves to the PERSON Syed Mahbubur Rahman",
          bool(r021) and r021[0]["speaker_identity"] == "PERSON:syed_mahbubur_rahman" and r021[0]["speaker_eligible"] is True)
        t("D4 RUPAK_021_B: 'Mahbubur' is not kept as a separate ORG speaker",
          not any(a["speaker_identity"] == "ORG:mahbubur" for a in ev.attributions))

        # RUPAK_014_B: inverted quote tag "warned BGMEA President Mahmud" and untagged quote continuation
        ev = _ev("RUPAK_014_B", "Tariff talks",
                 "The problem is compounded by the fact that India, China, and Indonesia are already in talks with the US. "
                 "If they manage to secure reduced tariffs, Bangladesh risks losing market share.\n\n"
                 "\"This is going to be massive,\" warned BGMEA President Mahmud.\n\n"
                 "\"About 20 percent of our garment exports go to the US. If costs rise, buyers will look elsewhere.\"\n\n"
                 "Bangladesh Knitwear Manufacturers and Exporters Association (BKMEA) Executive President Fazlee Shamim Ehsan "
                 "noted that Bangladesh's main rival in shirts, Indonesia, has been hit with a similar 36 percent duty.")
        d014 = _att(ev, None, "direct")
        t("D4 RUPAK_014_B: inverted tag 'warned BGMEA President Mahmud' gives PERSON:mahmud",
          any(a["paragraph_id"] == "P2" and a["speaker_identity"] == "PERSON:mahmud" and a["speaker_eligible"] for a in d014))
        t("D4 RUPAK_014_B: untagged quote paragraph inherits the speaker with its basis recorded",
          any(a["paragraph_id"] == "P3" and a["speaker_identity"] == "PERSON:mahmud"
              and a.get("resolution") == "untagged_quote_paragraph_continuation" for a in d014))

        # RUPAK_004_B: "announcing the first-ever monetary policy" is not a speech cue
        ev = _ev("RUPAK_004_B", "Policy rate",
                 "Bangladesh Bank (BB) has kept the policy rate unchanged at 9.5 percent for the October-December period "
                 "of this year, announcing the first-ever monetary policy on a quarterly basis, moving away from the "
                 "six-month cycle.")
        t("D4 RUPAK_004_B: 'announcing' (no content clause) is recorded as unregistered, no attribution",
          "announcing" in _unreg(ev) and not ev.attributions)

        # Quoted names and titles are not speech
        ev = _ev("RUPAK_095_A", "Road project",
                 "The \"Road Development from Rayerbazar Sluice Gate to Loha Bridge of Inner Circular Ring Road\" project "
                 "was approved in 2023 with an estimated cost of Tk974.59 crore.")
        t("D4 RUPAK_095_A: quoted project title is excluded with an explicit reason",
          "quoted_name_title_or_phrase_without_clause_or_speaker_cue" in _excl(ev) and not ev.attributions)
        ev = _ev("TONMOY_E0060_B", "Event",
                 "Themed \"Amar Mukti Aloy Aloy\" (My Liberation in Light), the event began at dawn with a soul-stirring "
                 "rendition of Raag Bhairavi.")
        t("D4 TONMOY_E0060_B: quoted theme is excluded with an explicit reason",
          "quoted_name_title_or_phrase_without_clause_or_speaker_cue" in _excl(ev) and not ev.attributions)

        # RUPAK_010_A: chain of pronoun speakers and an untagged quote paragraph
        ev = _ev("RUPAK_010_A", "Budget",
                 "Abul Hassan Mahmood Ali, the finance minister, said inflation remained high.\n\n"
                 "He mentioned that the Awami League government's actions helped to keep inflation within the 9% range. "
                 "Inflation reached 10% in 2010 after the Awami League came to power, up from about 9% in 2009.\n\n"
                 "\"However, in less than two years, the government was able to control inflation and was in the range of "
                 "5%-6% in the next decade.\"\n\n"
                 "In the last several years, he continued, the worldwide foreign exchange problems, exacerbated by the "
                 "Covid-19 pandemic and the Russia-Ukraine war, have caused inflation to rise.\n\n"
                 "\"We have taken all steps to control inflation and are considering what more we can do to curb it,\" he said.")
        t("D4 RUPAK_010_A: every attribution in the chain resolves to the finance minister",
          len(ev.attributions) >= 4 and all(a["speaker_identity"] == "PERSON:abul_hassan_mahmood_ali"
                                            and a["speaker_eligible"] is True for a in ev.attributions))

        # TONMOY_E0002_B: fronted content clause is a cue; "discussed formulating ..." is not
        ev = _ev("TONMOY_E0002_B", "Plastic bags",
                 "Syeda Rizwana Hasan, adviser for environment, forest and climate change in the interim government, has said "
                 "that starting October 1, supermarkets will no longer be allowed to use plastic shopping bags.\n\n"
                 "As an alternative, jute and cloth bags must be available for purchase in supermarkets or at their "
                 "entrances, the adviser announced during a meeting at the ministry's conference room in the Secretariat, "
                 "where stakeholders discussed formulating an action plan to implement the plastic bag ban.")
        t("D4 TONMOY_E0002_B: fronted clause before 'the adviser announced' is registered as an attribution",
          any(a["paragraph_id"] == "P2" for a in ev.attributions))
        t("D4 TONMOY_E0002_B: 'stakeholders discussed formulating ...' is not an attribution cue",
          "discussed" in _unreg(ev))
        # Evidence safeguard: an ambiguous pronoun is never resolved by recency
        ev = _ev("AMBIG", "Two officials",
                 "Finance Minister Anwar Hossain and Commerce Minister Rafiq Uddin met on Sunday.\n\n"
                 "He said the budget would be revised.")
        amb = _att(ev, "P2")
        t("D4 ambiguous 'He' between two persons stays unresolved (no recency fallback)",
          bool(amb) and all(a["speaker_eligible"] is False for a in amb))

    # v1.11 composite policy tests: exact coverage, valid zero, D2-N/A, and reasons.
    def _dim(name, score=None, status=STATUS_OK, qc=None, error=None):
        return {"status": status, "score": score, "qc_code": qc, "error": error}

    # All 16 score-availability patterns: full / partial / detection-only / unavailable.
    for mask in range(16):
        toy_dims = {}
        for idx, key in enumerate(DIMENSION_KEYS):
            if mask & (1 << idx):
                toy_dims[key] = _dim(key, score=(idx + 1) % 5)
            else:
                toy_dims[key] = _dim(key, None, f"{key}_SCORING_FAILED", error="synthetic evidence unavailable")
        cp = calculate_composite(toy_dims, 2)
        n = sum(1 for key in DIMENSION_KEYS if mask & (1 << DIMENSION_KEYS.index(key)))
        expect = "FULL" if n == 4 else "PARTIAL" if n in (2, 3) else "DETECTION_ONLY" if n == 1 else "UNAVAILABLE"
        t(f"v1.11 availability mask {mask:04b} -> {expect}", cp["status"] == expect)

    p3 = calculate_composite({
        "D1": _dim("D1", 3), "D2": _dim("D2", 2), "D3": _dim("D3", 1),
        "D4": _dim("D4", None, D4_SCORING_FAILED, error="RuntimeError: FastCoref model failed to load"),
    })
    t("v1.11 three-dimension partial formula = 50.00", p3["NDS_PARTIAL"] == 50.0 and p3["final_NDS"] == 50.0)
    t("v1.11 three-dimension partial bounds = 37.50–62.50",
      p3["lower_bound"] == 37.5 and p3["upper_bound"] == 62.5)
    t("v1.11 partial records missing technical dimension", p3["technical_failure_dimensions"] == ["D4"]
      and p3["partial_contains_technical_failure"] is True)

    p2 = calculate_composite({
        "D1": _dim("D1", 3), "D2": _dim("D2", 2),
        "D3": _dim("D3", None, D3_SCORING_FAILED, error="insufficient evidence"),
        "D4": _dim("D4", None, D4_SCORING_FAILED, error="unresolved source"),
    })
    t("v1.11 two-dimension partial formula = 62.50", p2["NDS_PARTIAL"] == 62.5)
    t("v1.11 two-dimension bounds = 31.25–81.25",
      p2["lower_bound"] == 31.25 and p2["upper_bound"] == 81.25)

    zero_pair = calculate_composite({
        "D1": _dim("D1", 0), "D2": _dim("D2", 0),
        "D3": _dim("D3", None, D3_SCORING_FAILED), "D4": _dim("D4", None, D4_SCORING_FAILED),
    })
    t("v1.11 measured zero values count as available dimensions",
      zero_pair["available_dimensions"] == 2 and zero_pair["NDS_PARTIAL"] == 0.0
      and zero_pair["divergence_detected"] is False)

    d2na_full = calculate_composite({
        "D1": _dim("D1", 2), "D2": _dim("D2", None, STATUS_NA, D2_NA_VALID),
        "D3": _dim("D3", 3), "D4": _dim("D4", 1),
    })
    t("v1.11 preserves full D2-N/A denominator 12", d2na_full["status"] == "FULL"
      and d2na_full["NDS_FULL"] == 50.0 and d2na_full["applicable_dimensions"] == 3)

    d2na_partial = calculate_composite({
        "D1": _dim("D1", 2), "D2": _dim("D2", None, STATUS_NA, D2_NA_VALID),
        "D3": _dim("D3", 3), "D4": _dim("D4", None, D4_SCORING_FAILED, error="model unavailable"),
    })
    t("v1.11 D2-N/A partial has two measured of three applicable dimensions",
      d2na_partial["status"] == "PARTIAL" and d2na_partial["NDS_PARTIAL"] == 62.5
      and d2na_partial["dimension_coverage"] == 50.0
      and d2na_partial["applicable_coverage"] == round(200/3, 2))

    d3nc = calculate_composite({
        "D1": _dim("D1", 2), "D2": _dim("D2", 2),
        "D3": _dim("D3", None, STATUS_NON_COMPARABLE, D3_NON_COMPARABLE_OUTCOMES),
        "D4": _dim("D4", 1),
    })
    t("v1.11 D3 non-comparable is not zero and permits 3D partial",
      d3nc["NDS_PARTIAL"] == round(100 * 5 / 12, 2)
      and d3nc["non_comparable_dimensions"] == ["D3"])

    one = calculate_composite({
        "D1": _dim("D1", 4), "D2": _dim("D2", None, D2_SCORING_FAILED),
        "D3": _dim("D3", None, D3_SCORING_FAILED), "D4": _dim("D4", None, D4_SCORING_FAILED),
    })
    t("v1.11 one dimension is detection-only, no NDS", one["status"] == "DETECTION_ONLY"
      and one["final_NDS"] is None and one["divergence_detected"] is True)
    none = calculate_composite({key: _dim(key, None, f"{key}_SCORING_FAILED") for key in DIMENSION_KEYS})
    t("v1.11 zero dimensions is unavailable", none["status"] == "UNAVAILABLE" and none["final_NDS"] is None)

    t("v1.11 full four-dimension formula unchanged",
      calculate_composite({"D1": _dim("D1", 3), "D2": _dim("D2", 1.6),
                           "D3": _dim("D3", 2), "D4": _dim("D4", 1)})["NDS_FULL"] == 47.5)
    t("v1.11 identical coverage patterns share comparison group",
      calculate_composite({"D1": _dim("D1", 1), "D2": _dim("D2", 2),
                           "D3": _dim("D3", None, D3_SCORING_FAILED),
                           "D4": _dim("D4", None, D4_SCORING_FAILED)})["comparison_group"] == "PARTIAL_D1+D2")

    print(f"Self-test: {passed} passed, {len(failed)} failed")
    for f in failed:
        print("  FAILED:", f)
    return 0 if not failed else 1


def run_pin_models(args) -> int:
    cfg = resolve_event_threshold(build_config(args.config), args.threshold_json, None)
    registry = ModelRegistry(cfg)
    event_encoder = registry.event_encoder()
    similarity_encoder = registry.similarity_encoder()
    absa = registry.absa()
    nli = registry.nli()
    spacy_nlp = registry.spacy()

    cfg["event_alignment"]["model_revision"] = event_encoder.revision
    cfg["similarity_model"]["model_revision"] = similarity_encoder.revision
    cfg["D2"]["model_revision"] = absa.revision
    cfg["D3"]["model_revision"] = nli.revision
    cfg["shared_nlp"]["model_package_version"] = str(getattr(spacy_nlp, "meta", {}).get("version", ""))
    if not cfg["shared_nlp"]["model_package_version"]:
        raise RuntimeError("Could not resolve the loaded spaCy model package version.")
    for name, revision in (
        ("event encoder", event_encoder.revision),
        ("similarity encoder", similarity_encoder.revision),
        ("D2 ABSA", absa.revision),
        ("D3 NLI", nli.revision),
    ):
        if not re.fullmatch(r"[0-9a-f]{40}", str(revision or "")):
            raise RuntimeError(f"Could not pin {name} to an exact 40-character commit hash: {revision}")
    cfg["model_revisions_pinned"] = True
    cfg["model_pin_timestamp_utc"] = utc_now()
    write_json(Path(args.out), cfg)
    print(f"Pinned configuration written to {Path(args.out).resolve()}")
    return 0


def run_freeze_config(args) -> int:
    cfg = build_config(args.config)
    if not cfg.get("model_revisions_pinned"):
        raise ValueError("Run pin-models first.")
    if not cfg.get("event_alignment", {}).get("threshold_json_sha256"):
        raise ValueError("The config has no calibrated threshold JSON hash.")
    report_path = Path(str(args.validation_report))
    if not report_path.is_file():
        raise FileNotFoundError(
            "freeze-config requires a validation report for the labelled D1/D2/D3/D4 threshold "
            f"validation run: {report_path}"
        )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        raise ValueError("Validation report must be a JSON object.")
    dataset_sha = str(report.get("dataset_sha256") or report.get("calibration_dataset_sha256") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", dataset_sha):
        raise ValueError(
            "Validation report must contain a 64-character dataset_sha256 for the labelled "
            "validation set that produced the D1/D2/D3/D4 threshold decisions."
        )
    evaluated_sha = str(report.get("scoring_config_sha256") or "").strip()
    if evaluated_sha != scoring_config_sha256(cfg):
        raise ValueError(
            "The validation report's scoring_config_sha256 must match the exact non-alignment scoring config evaluated. "
            "Record it from the evaluation run manifest, not by copying it after evaluation."
        )
    evaluated_source_sha = str(report.get("pipeline_source_sha256") or "").strip()
    current_source_sha = pipeline_source_sha256()
    if evaluated_source_sha != current_source_sha:
        raise ValueError(
            "The validation report's pipeline_source_sha256 must match the exact Python source file evaluated. "
            "Re-run labelled validation with this code version and copy the source hash from its run_manifest.json."
        )
    cfg["task_thresholds_status"] = "FROZEN"
    cfg["task_thresholds_version"] = str(args.version).strip()
    cfg["task_thresholds_note"] = str(args.note).strip()
    cfg["task_thresholds_validation"] = {
        "validated_at_utc": utc_now(),
        "validation_dataset_sha256": dataset_sha,
        "validation_report": report_path.name,
        "validation_report_sha256": hashlib.sha256(report_path.read_bytes()).hexdigest(),
        "scoring_config_sha256": evaluated_sha,
        "pipeline_source_sha256": evaluated_source_sha,
        "metrics": {
            k: report[k] for k in (
                "pairs", "d1_agreement", "d2_agreement", "d3_agreement", "d4_agreement",
                "nds_mae", "event_threshold", "notes",
            ) if k in report
        },
        "thresholds_sha256": task_thresholds_sha256(cfg),
    }
    validate_task_configuration(cfg, allow_provisional=False)
    write_json(Path(args.out), cfg)
    print(f"Frozen production config written to {Path(args.out).resolve()} (config_hash={config_hash(cfg)})")
    return 0


def run_init_config(args) -> int:
    cfg = build_config(args.config)
    write_json(Path(args.out), cfg)
    print(f"Configuration written to {Path(args.out).resolve()} (config_hash={config_hash(cfg)})")
    return 0


def run_scoring_fingerprint(args) -> int:
    cfg = build_config(args.config)
    print(scoring_config_sha256(cfg))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Automated Narrative Divergence Score (NDS) pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__,
    )
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("self-test", help="run built-in tests")
    check = sub.add_parser("check-environment", help="load and exercise configured models")
    check.add_argument("--config", default=None)

    ic = sub.add_parser("init-config", help="write the default versioned configuration")
    ic.add_argument("--out", default="nds_config.json")
    ic.add_argument("--config", default=None)

    fingerprint = sub.add_parser("scoring-fingerprint", help="print the non-alignment scoring configuration SHA-256")
    fingerprint.add_argument("--config", required=True)

    pm = sub.add_parser("pin-models", help="load models and write a config with exact model/package revisions")
    pm.add_argument("--threshold-json", required=True)
    pm.add_argument("--config", default=None)
    pm.add_argument("--out", default="nds_pinned_config.json")

    fr = sub.add_parser("freeze-config", help="freeze the reviewed D1–D4 scoring configuration for production")
    fr.add_argument("--config", required=True)
    fr.add_argument("--version", required=True)
    fr.add_argument("--note", required=True)
    fr.add_argument("--validation-report", required=True,
                   help="labelled validation JSON with dataset_sha256 and the run's scoring_config_sha256")
    fr.add_argument("--out", default="nds_frozen_config.json")

    def thr_args(sp):
        sp.add_argument("--threshold-json", default=None)
        sp.add_argument("--event-threshold", type=float, default=None)
        sp.add_argument("--allow-provisional", action="store_true")

    sc = sub.add_parser("score", help="Stages 1-6: score two URLs, two texts or a whole dataset")
    thr_args(sc)
    sc.add_argument("--config", default=None)
    sc.add_argument("--out", default="nds_run")
    sc.add_argument("--dataset", nargs="+", default=None)
    sc.add_argument("--fetch-missing", action="store_true")
    sc.add_argument("--url-a", default=None)
    sc.add_argument("--url-b", default=None)
    sc.add_argument("--text-a", default=None)
    sc.add_argument("--text-b", default=None)
    sc.add_argument("--headline-a", default=None)
    sc.add_argument("--headline-b", default=None)
    sc.add_argument("--publisher-a", default=None)
    sc.add_argument("--publisher-b", default=None)
    sc.add_argument("--pair-id", default=None)

    dm = sub.add_parser("demo", help="score the built-in synthetic demo pair")
    thr_args(dm)
    dm.add_argument("--config", default=None)
    dm.add_argument("--out", default="nds_demo")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("transformers", "sentence_transformers", "urllib3", "filelock", "huggingface_hub", "trafilatura"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.cmd == "self-test":
        return run_self_test()
    if args.cmd == "check-environment":
        cfg = build_config(args.config)
        preflight_models(cfg, ModelRegistry(cfg))
        return 0
    if args.cmd == "init-config":
        return run_init_config(args)
    if args.cmd == "scoring-fingerprint":
        return run_scoring_fingerprint(args)
    if args.cmd == "pin-models":
        return run_pin_models(args)
    if args.cmd == "freeze-config":
        return run_freeze_config(args)
    if args.cmd == "score":
        return run_score(args)
    if args.cmd == "demo":
        return run_demo(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
