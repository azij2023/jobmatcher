import re
from matching.management_roles import is_entry_management_title
from matching.experience import (
    DEFAULT_MAX_EXPERIENCE_YEARS,
    experience_requirement_ranges,
    has_explicit_fresher_signal,
    has_explicit_zero_experience_signal,
    meets_early_career_experience_rule,
    meets_fresher_experience_rule,
)

def flatten_skills(skills: dict) -> dict:
    flat = {}
    for group in skills.values():
        for k, v in group.items():
            flat[k] = v
    return flat

def match_role_category(job: dict, profile: dict) -> dict | None:
    """
    Matches the job title and extracted role against the prioritized role mapping.
    1. First evaluates specific role title matches (sorted by pattern length descending,
       with lower tier number as tie-breaker so Tier 1 Applied Scientist takes precedence).
    2. Checks an extracted category when the posting also supports that field.
    3. Finally checks fallback in general target_roles list.
    """
    title = job.get("title", "").lower()
    extracted_role = job.get("role_type", "").lower()
    extracted_category = job.get("role_category", "").lower().strip()

    role_mapping = profile.get("role_mapping", [])

    # Pass 1: Most specific role pattern match (sorted by length descending, lower tier number tiebreaker)
    all_role_candidates = []
    for tier_info in role_mapping:
        for role_pattern in tier_info["roles"]:
            all_role_candidates.append((len(role_pattern), -tier_info["tier"], role_pattern.lower(), tier_info))

    all_role_candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)

    for _, _, role_pattern, tier_info in all_role_candidates:
        pattern = rf"\b{re.escape(role_pattern)}\b"
        if re.search(pattern, title) or re.search(pattern, extracted_role):
            return tier_info

    # A predicted category alone does not establish that the actual job is a target role.
    category_evidence = {
        "data science": r"\b(?:data|analytics?|machine learning|artificial intelligence|ai|ml|statistics?|quantitative)\b",
        "applied scientist / ml research": r"\b(?:scientist|research|machine learning|artificial intelligence|ai|ml)\b",
        "decision science": r"\b(?:decision|quantitative|analytics?|data)\b",
        "or / optimization": r"\b(?:optimization|operations research|supply chain|logistics|inventory)\b",
        "product": r"\b(?:product|apm)\b",
        "strategy / programs": r"\b(?:strategy|program|project|operations|analytics?|business analyst)\b",
        "forecasting": r"\b(?:forecast|time series|demand planning)\b",
        "ml engineering": r"\b(?:machine learning|ml|ai|artificial intelligence)\b",
        "data engineering adjacent": r"\b(?:data|analytics?|etl|software engineer)\b",
    }
    unrelated_activity = re.search(r"\b(?:ambassador|video creation|video editor|trainer|recruiter)\b", title)
    if extracted_category and not unrelated_activity:
        for tier_info in role_mapping:
            category = tier_info["category"].lower()
            evidence = category_evidence.get(category)
            if extracted_category == category and evidence and re.search(evidence, title):
                return tier_info

    # Pass 3: Fallback check in general target_roles list
    for target in profile.get("target_roles", []):
        target_lower = target.lower()
        pattern = rf"\b{re.escape(target_lower)}\b"
        if re.search(pattern, title) or re.search(pattern, extracted_role):
            return {
                "tier": 99,
                "priority": "General",
                "badge": "[*]",
                "category": "Target Role",
                "weight": 0.70
            }

    return None

def score_job(job: dict, profile: dict) -> dict:
    title = job.get("title", "").lower()
    seniority = job.get("seniority", "").lower()
    min_exp = job.get("min_years_experience")
    max_exp = job.get("max_years_experience")
    hours_ago = job.get("hours_ago")
    url = job.get("url", "").lower()

    # 0. Check Freshness Filter (Retention window up to 30 days)
    max_age_hours = profile.get("freshness", {}).get("max_age_hours", 720)
    if hours_ago is not None and hours_ago > max_age_hours:
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Job posted {hours_ago}h ago (older than {max_age_hours}h limit)"
        }

    # 0a. Guardrail against generic placeholder companies and SEO search redirect URLs
    company = job.get("company", "").lower().strip()
    if company in ["tech company", "other organization not listed here", "unknown"]:
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Generic or placeholder company: '{company}'"
        }
    if any(bad in title for bad in ["jobs in", "job vacancies", "salary in", "vacancies in", "mba fresher or"]):
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Title appears to be an SEO aggregator category page: '{title}'"
        }
    if "indeed.com/jobs?q=" in url or "-jobs-in-india" in url:
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"URL is a search redirect rather than a direct requisition link"
        }

    # 0b. Platform Recognition (LinkedIn, Naukri, Indeed, Wellfound, Direct ATS)
    platform = "Direct Company Portal"
    if "linkedin.com" in url:
        platform = "LinkedIn"
    elif "naukri.com" in url:
        platform = "Naukri"
    elif "indeed.com" in url:
        platform = "Indeed"
    elif "wellfound.com" in url:
        platform = "Wellfound"
    elif "unstop.com" in url:
        platform = "Unstop"
    elif any(ats in url for ats in ["greenhouse.io", "lever.co", "workday", "smartrecruiters", "ashbyhq"]):
        platform = "Direct ATS"

    # Optional exclude check only if explicitly configured in profile
    exclude_aggs = profile.get("freshness", {}).get("exclude_aggregators", [])
    for agg in exclude_aggs:
        if agg and agg in url:
            return {
                "rejected": True,
                "final_score": 0.0,
                "rejection_reason": f"Platform '{agg}' excluded by profile configuration."
            }

    # 1. Check Hard Exclusion Keywords & Senior / Experienced Levels in Title
    title_lower = title.lower()
    raw_desc = job.get('raw_description', '').lower()
    full_text = f"{title_lower} {raw_desc}"

    # Reject Senior / Lead / Principal / Staff / Manager in title
    if re.search(r'\b(?:senior|sr\b|sr\.|staff|principal|lead|head of|director|vp|vice president|manager|architect)\b', title_lower):
        if not (is_entry_management_title(title_lower) or re.search(r'\b(?:intern|trainee)\b', title_lower)):
            return {
                "rejected": True,
                "final_score": 0.0,
                "rejection_reason": f"Senior title keyword in '{title}'"
            }

    # Reject explicit level-number suffixes, not experience ranges in the title.
    if re.search(r'\b(?:ii|iii|iv|v)\b|\s+(?:2|3|4)\s*$', title_lower) and any(w in title_lower for w in ['scientist', 'engineer', 'analyst', 'specialist', 'researcher', 'consultant', 'developer']):
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Experienced level (II/III/IV) in title '{title}'"
        }

    for bad in profile.get("job_filters", {}).get("exclude_keywords", []):
        bad_lower = bad.lower().strip()
        
        # Exception: Allow APM / Associate Product Manager despite 'manager'
        if bad_lower == "manager":
            if is_entry_management_title(title_lower):
                continue

        pattern = rf"\b{re.escape(bad_lower)}\b" if not bad_lower.endswith(("+", ".")) else re.escape(bad_lower)
        if re.search(pattern, title_lower):
            return {
                "rejected": True,
                "final_score": 0.0,
                "rejection_reason": f"Title contains excluded keyword: '{bad}'"
            }
        
        # For domain-specific or stale keywords (accounting, bookkeeping, 2 weeks ago, etc.), reject if in description
        if any(term in bad_lower for term in ["accounting", "bookkeeping", "fixed asset", "taxation", "bank charges", "weeks ago", "month ago"]):
            if re.search(pattern, raw_desc):
                return {
                    "rejected": True,
                    "final_score": 0.0,
                    "rejection_reason": f"Description contains excluded domain/stale keyword: '{bad}'"
                }

    max_allowed_exp = profile.get("job_filters", {}).get(
        "max_experience_years", DEFAULT_MAX_EXPERIENCE_YEARS
    )

    # Older fallback-parser feed entries stored zero years when requirements were absent.
    if job.get("analysis_method") == "fallback" and job.get("experience_source") != "publisher":
        experience_ranges = experience_requirement_ranges(full_text)
        if experience_ranges:
            min_exp = min(lower for lower, _ in experience_ranges)
            max_exp = max(upper for _, upper in experience_ranges)
        elif has_explicit_zero_experience_signal(full_text):
            min_exp = 0
            max_exp = None
        else:
            min_exp = None
            max_exp = None

    if profile.get("job_filters", {}).get("pure_freshers_only", False):
        if not meets_fresher_experience_rule(
            f"{full_text} {seniority}",
            max_allowed_exp,
            min_years_experience=min_exp,
        ):
            return {
                "rejected": True,
                "final_score": 0.0,
                "rejection_reason": (
                    f"Requires an explicit fresher/zero-year signal and no more than "
                    f"{max_allowed_exp} years with zero-year eligibility"
                )
            }
    elif not meets_early_career_experience_rule(
        f"{full_text} {seniority}",
        max_years=max_allowed_exp,
        min_years_experience=min_exp,
        max_years_experience=max_exp,
    ):
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": (
                f"Requires an early-career signal or a stated experience range within "
                f"{max_allowed_exp} years"
            )
        }

    # 2. Enforce the configured experience cap.
    if min_exp is not None and min_exp > max_allowed_exp:
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Requires {min_exp} years experience (max allowed: {max_allowed_exp} years)"
        }

    if max_exp is not None and max_exp > max_allowed_exp:
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Requires up to {max_exp} years experience (max allowed: {max_allowed_exp} years)"
        }

    over_cap = next(
        (upper for _, upper in experience_requirement_ranges(full_text) if upper > max_allowed_exp),
        None,
    )
    if over_cap is not None:
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Requires up to {over_cap} years experience (max allowed: {max_allowed_exp} years)"
        }

    # 3. Check Seniority / Level Filter
    acceptable_seniorities = set(profile.get("seniority", {}).get("acceptable", []))
    exclude_seniorities = set(profile.get("seniority", {}).get("exclude", []))

    if seniority in exclude_seniorities and not (seniority == "manager" and is_entry_management_title(title_lower)):
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": f"Seniority '{seniority}' is excluded"
        }

    # 4. Check Role Match against 9 Prioritized Categories
    role_match = match_role_category(job, profile)
    if not role_match:
        return {
            "rejected": True,
            "final_score": 0.0,
            "rejection_reason": "Job does not match any target role category"
        }

    role_priority_weight = role_match.get("weight", 0.7)

    # 5. Calculate Skill Alignment Score
    profile_skills = flatten_skills(profile.get("skills", {}))
    required_skills = [s.lower().strip().replace(" ", "_").replace("-", "_") for s in job.get("required_skills", [])]
    nice_to_have = [s.lower().strip().replace(" ", "_").replace("-", "_") for s in job.get("nice_to_have", [])]

    # If required_skills not pre-extracted, automatically discover matching skills from raw_description
    desc = job.get("raw_description", "").lower()
    if not required_skills and desc:
        found_skills = []
        for s in profile_skills.keys():
            s_clean = s.replace("_", " ")
            if re.search(rf"\b{re.escape(s_clean)}\b", desc):
                found_skills.append(s)
        required_skills = found_skills

    if required_skills:
        matched_required = [s for s in required_skills if s in profile_skills]
        missing_required = [s for s in required_skills if s not in profile_skills]
        skill_score = sum(profile_skills[s] for s in matched_required) / len(required_skills)
    else:
        matched_required = []
        missing_required = []
        skill_score = 0.70  # Default neutral score if no specific skills listed

    # Nice to have bonus (up to 0.08)
    matched_nice = [s for s in nice_to_have if s in profile_skills]
    nice_bonus = min(0.08, 0.02 * len(matched_nice))

    # 6. Seniority Fit Score (Reward pure entry-level indicators)
    entry_indicators = ["intern", "fresher", "trainee", "junior", "associate", "entry", "graduate", "new grad"]
    if seniority in acceptable_seniorities or any(ind in title for ind in entry_indicators):
        seniority_score = 1.0
    else:
        seniority_score = 0.80

    # 7. Location Filter & Fit Score (India-focused)
    job_location = job.get("location", "").lower()
    preferred_cities = [c.lower() for c in profile.get("locations", {}).get("preferred_cities", [])]
    acceptable_locs = [c.lower() for c in profile.get("locations", {}).get("acceptable", [])]

    is_india = (
        any(city in job_location for city in preferred_cities) or
        any(acc in job_location for acc in acceptable_locs) or
        "india" in job_location or
        any(city in job_location for city in ("vadodara", "chandigarh")) or
        any(term in job_location for term in ("apac", "asia pacific", "asia-pacific"))
    )
    is_worldwide_remote = (
        profile.get("locations", {}).get("allow_worldwide_remote", False) and
        any(term in job_location for term in ("worldwide", "anywhere", "global"))
    )
    is_remote_location_unverified = (
        job.get("location_unverified", False) and "remote" in job_location
    )

    if profile.get("locations", {}).get("require_india_only", True):
        if not is_india and not is_worldwide_remote and not is_remote_location_unverified:
            return {
                "rejected": True,
                "final_score": 0.0,
                "rejection_reason": f"Location '{job.get('location')}' is outside India or worldwide remote."
            }

    if any(city in job_location for city in preferred_cities):
        location_score = 1.0
    elif is_india:
        location_score = 0.95
    elif is_worldwide_remote:
        location_score = 0.85
    elif is_remote_location_unverified:
        location_score = 0.60
    else:
        location_score = 0.50

    # 8. Early-career alignment bonus (+0.05)
    fresher_text = f"{title} {desc}".lower()
    is_fresher = (
        seniority in ["fresher", "intern", "trainee", "apprentice"] or
        has_explicit_fresher_signal(fresher_text) or
        (min_exp is not None and min_exp == 0)
    )
    fresher_bonus = 0.05 if is_fresher else 0.0

    # 9. Composite Weighted Final Score Calculation
    # Weights: Skills (40%), Role Category Priority (35%), Seniority (15%), Location (10%) + bonuses
    final_score = (
        skill_score * 0.40 +
        role_priority_weight * 0.35 +
        seniority_score * 0.15 +
        location_score * 0.10 +
        nice_bonus +
        fresher_bonus
    )
    final_score = round(min(1.0, max(0.0, final_score)), 3)

    min_threshold = profile.get("job_filters", {}).get("minimum_match_score", 0.60)
    rejected = final_score < min_threshold

    return {
        "rejected": rejected,
        "final_score": final_score,
        "rejection_reason": f"Score {final_score} below minimum threshold {min_threshold}" if rejected else None,
        "tier": role_match.get("tier"),
        "priority": role_match.get("priority"),
        "badge": role_match.get("badge"),
        "category": role_match.get("category"),
        "platform": platform,
        "is_fresher": is_fresher,
        "min_years_experience": min_exp,
        "max_years_experience": max_exp if job.get("analysis_method") == "fallback" else job.get("max_years_experience"),
        "skill_match_rate": round(len(matched_required) / len(required_skills), 2) if required_skills else 1.0,
        "matched_skills": matched_required,
        "missing_skills": missing_required,
        "matched_nice_to_have": matched_nice
    }
