import { useState, useEffect, useRef } from "react";
import "../css/home.css";
import ResumeEditor from "../components/ResumeEditor";
import ResumePreview from "../components/ResumePreview";
import { useResume } from "../hooks/useResume";
import { defaultResume } from "../data/defaultResume";
import AIScoreWidget from "../components/AIScoreWidget";
import { analyzeResume, fetchAPIAnalysis, getCachedAnalysis, setCachedAnalysis, getResumeSignature } from "../services/aiScorer";
import { useDialog } from "../context/useDialog";

const PROFESSION_TITLES = {
  it: "IT Resume Builder",
  healthcare: "Healthcare Resume Builder",
  education: "Education Resume Builder",
  management: "Management Resume Builder",
  engineering: "Engineering Resume Builder",
  business: "Business & Accountancy Resume Builder",
  customs: "Customs Administration Resume Builder",
  safety: "Safety Officer Resume Builder",
  designer: "Graphic Design Resume Builder",
  data: "Data Analytics Resume Builder",
  sales: "Sales & Account Executive Resume Builder",
  hr: "Behavioral Health & Social Services Resume Builder",
  general: "Resume Builder",
};

function Home({ profession, user, onBack, plan, onNavigateAuth }) {
  const { showConfirm } = useDialog();
  const {
    resume,
    setResume,
    saved,
    isInitialized,
    updatePersonal,
    updateLocation,
    updateHeadline,
    updateSummary,
    updateTechnicalSkill,
    updateUserType,
    resetResume,
  } = useResume(profession, user);

  const [mobileTab, setMobileTab] = useState("edit");
  const [analysisResult, setAnalysisResult] = useState(() => analyzeResume(resume || defaultResume, profession));
  const [syncing, setSyncing] = useState(false);
  const [mascotMoodOverride, setMascotMoodOverride] = useState(null);
  const [previewScale, setPreviewScale] = useState(1);
  const [headerCollapsed, setHeaderCollapsed] = useState(false);
  const [pageCount, setPageCount] = useState(1);

  const hasSyncedInitially = useRef(false);
  const lastSyncedResumeRef = useRef(null);

  // Reset sync check flag and load cached or local analysis when profession or userType changes
  useEffect(() => {
    hasSyncedInitially.current = false;
    const cached = getCachedAnalysis(profession, resume || defaultResume);
    if (cached) {
      setAnalysisResult(cached);
    } else {
      const local = analyzeResume(resume || defaultResume, profession);
      setAnalysisResult(local);
      setCachedAnalysis(profession, resume || defaultResume, local);
    }
  }, [profession, resume?.userType]);

  useEffect(() => {
    const handleResize = () => {
      const panel = document.querySelector(".panel-preview");
      if (panel) {
        const padding = 48; // padding and spacing tolerance
        const availableWidth = panel.clientWidth - padding;
        const targetWidth = 816; // 8.5in in pixels
        if (availableWidth < targetWidth && availableWidth > 0) {
          setPreviewScale(availableWidth / targetWidth);
        } else {
          setPreviewScale(1);
        }
      }
    };

    window.addEventListener("resize", handleResize);
    const timer = setTimeout(handleResize, 150);

    return () => {
      window.removeEventListener("resize", handleResize);
      clearTimeout(timer);
    };
  }, [mobileTab]);

  useEffect(() => {
    setHeaderCollapsed(false); // reset header on tab switch

    const panels = document.querySelectorAll(".panel");
    const handleScroll = (e) => {
      const scrollTop = e.target.scrollTop;
      // If user scrolls down more than 40px, collapse the header on mobile
      if (scrollTop > 40) {
        setHeaderCollapsed(true);
      } else {
        setHeaderCollapsed(false);
      }
    };

    panels.forEach((panel) => {
      panel.addEventListener("scroll", handleScroll);
    });

    return () => {
      panels.forEach((panel) => {
        panel.removeEventListener("scroll", handleScroll);
      });
    };
  }, [mobileTab]);



  // Debounced real-time analysis sync ONLY whenever resume actually changes
  useEffect(() => {
    if (!isInitialized) return;

    const currentSig = getResumeSignature(resume);
    const lastSig = getResumeSignature(lastSyncedResumeRef.current);
    const resumeChanged = currentSig !== lastSig;

    const runSync = async () => {
      setSyncing(true);
      try {
        const res = await fetchAPIAnalysis(resume, profession);
        setAnalysisResult(res);
        setCachedAnalysis(profession, resume, res);
        lastSyncedResumeRef.current = resume;
      } catch (e) {
        console.error("Failed syncing analysis with backend:", e);
      } finally {
        setSyncing(false);
      }
    };

    // On initial load or when switching profession/form type
    if (!hasSyncedInitially.current) {
      hasSyncedInitially.current = true;
      lastSyncedResumeRef.current = resume;
      const cached = getCachedAnalysis(profession, resume);
      if (cached) {
        setAnalysisResult(cached);
        return; // Cached analysis is valid and up-to-date! No API call required.
      }
      runSync();
      return;
    }

    // If there are no literal changes to the resume data, skip everything
    if (!resumeChanged) {
      return;
    }

    // Subsequent edits are debounced by 1.5 seconds
    const timer = setTimeout(runSync, 1500);

    return () => clearTimeout(timer);
  }, [resume, profession, isInitialized]);


  const handleExport = async () => {
    // ensure preview is visible
    setMobileTab("preview");

    setTimeout(() => {
      const originalTitle = document.title;
      const name = (
        resume?.personal?.fullName ||
        resume?.headline ||
        "Resume"
      ).toUpperCase();
      document.title = name;

      const restoreTitle = () => {
        document.title = originalTitle;
        window.removeEventListener("afterprint", restoreTitle);
      };

      window.addEventListener("afterprint", restoreTitle);
      window.print();

      // Fallback in case afterprint doesn't fire immediately/properly
      setTimeout(restoreTitle, 500);
    }, 250);
  };

  const handleReset = async () => {
    const confirmed = await showConfirm(
      "Clear all resume data? This cannot be undone.",
      "Reset Resume",
      { countdownSeconds: 5 }
    );
    if (confirmed) {
      await resetResume();
      if (onBack) {
        onBack();
      }
    }
  };

  const themeClass =
    resume.userType === "student" ? "theme-student" : "theme-professional";

  return (
    <div className={`app ${themeClass} theme-skeuo ${headerCollapsed ? "header-collapsed" : ""}`}>

      <header className="app-header">
        <div className="header-brand" style={{ display: "flex", flexDirection: "row", alignItems: "center", gap: "8px" }}>
          <svg className="logo-svg" width="28" height="28" viewBox="0 0 34 34" fill="none" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <linearGradient id="editorBodyGrad" x1="0%" y1="0%" x2="100%" y2="100%">
                <stop offset="0%" stopColor="#475569" />
                <stop offset="100%" stopColor="#1e293b" />
              </linearGradient>
            </defs>
            {/* Body */}
            <circle cx="17" cy="21" r="9.5" fill="url(#editorBodyGrad)" />
            {/* Hat Brim */}
            <rect x="6" y="9.5" width="22" height="2.5" rx="0.8" fill="#1e293b" />
            {/* Hat Ribbon */}
            <rect x="10" y="8" width="14" height="1.5" fill="#ea580c" />
            {/* Hat Crown */}
            <rect x="10" y="1" width="14" height="7" rx="1" fill="#1e293b" />
            {/* Eyes */}
            <circle cx="13.5" cy="19" r="2.2" fill="#ffffff" />
            <circle cx="13.5" cy="19" r="1.1" fill="#0f172a" />
            <circle cx="20.5" cy="19" r="2.2" fill="#ffffff" />
            <circle cx="20.5" cy="19" r="1.1" fill="#0f172a" />
            {/* Monocle */}
            <circle cx="20.5" cy="19" r="3.6" stroke="#f59e0b" strokeWidth="0.9" fill="none" />
            <path d="M23.5 21.5 C25 24 24 26 22 28.5" stroke="#f59e0b" stroke-width="0.5" stroke-dasharray="1.2 0.8" fill="none" />
            {/* Mustache */}
            <path d="M 17 23.5 C 13.5 21, 7.5 23.5, 5.5 27 C 7.5 27, 13 25.5, 17 24.5 C 21 25.5, 26.5 27, 28.5 27 C 26.5 23.5, 20.5 21, 17 23.5 Z" fill="#ffffff" />
          </svg>
          <h1 style={{ margin: 0 }}>{PROFESSION_TITLES[profession] || "Resora"}</h1>
        </div>
        {onBack && (
          <div style={{ marginLeft: "1rem" }}>
            <button type="button" className="btn btn-ghost" onClick={onBack}>
              ← Back
            </button>
          </div>
        )}
        <div className="header-actions">
          <span className={`save-status ${saved ? "saved" : "saving"}`}>
            {saved ? "Saved" : "Saving…"}
          </span>
          <div className="user-type-switch-wrapper">
            <div className="track-hint-bubble">
              <div className="track-hint-arrow" />
              <svg className="track-hint-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
                <circle cx="12" cy="12" r="10" fill="#ea580c" />
                <path d="M12 16v-4M12 8h.01" stroke="#ffffff" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
              <span className="track-hint-text">
                Toggle Professional / Student
              </span>
            </div>
            <label htmlFor="user-type-switch" className="user-type-switch" aria-label="Toggle Professional or Student Track">
              <input
                type="checkbox"
                id="user-type-switch"
                checked={resume.userType === "student"}
                onChange={(e) => updateUserType(e.target.checked ? "student" : "professional")}
              />
              <span>Professional</span>
              <span>Student</span>
            </label>
            <div className="ats-tooltip-bubble track-tooltip-bubble">
              <h4>Student Mode</h4>
              <p>
                Includes <strong>school-related achievements</strong> (student orgs, competitions, honors &amp; awards) and places <strong>Education &amp; Projects</strong> first.
              </p>
              <h4>Professional Mode</h4>
              <p>
                <strong>Hides school-related achievements</strong> and leads with <strong>Work Experience</strong> first, keeping your resume focused on career history.
              </p>
            </div>
          </div>
          <div className="format-badge-container">
            <span className="format-badge">ATS Standard Format</span>
            <div className="ats-tooltip-bubble">
              <h4>What is ATS?</h4>
              <p>
                An <strong>Applicant Tracking System</strong> is software recruiters use to scan, parse, and filter candidate resumes for relevant skills and keywords.
              </p>
              <h4>Why it matters:</h4>
              <p>
                Resora generates clean, single-column documents. By avoiding complex graphic assets, tables, or text columns, it guarantees <strong>100% parsing accuracy</strong> when processed by hiring algorithms.
              </p>
            </div>
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-export"
            onClick={handleExport}
            onMouseEnter={() => setMascotMoodOverride("excited")}
            onMouseLeave={() => setMascotMoodOverride(null)}
          >
            Export
          </button>
          <button
            type="button"
            className="btn btn-ghost"
            onClick={handleReset}
            onMouseEnter={() => setMascotMoodOverride("frantic")}
            onMouseLeave={() => setMascotMoodOverride(null)}
          >
            Clear All
          </button>
        </div>
      </header>

      <div className={`mobile-tabs mode-${mobileTab}`} aria-label="View switch toggle">
        <div className="mobile-tab-slider" aria-hidden="true" />
        <button
          type="button"
          className={`mobile-tab-btn ${mobileTab === "edit" ? "active" : ""}`}
          onClick={() => setMobileTab("edit")}
          aria-label="Edit mode"
        >
          <svg className="tab-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7" />
            <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z" />
          </svg>
          <span>Edit</span>
        </button>
        <button
          type="button"
          className={`mobile-tab-btn ${mobileTab === "preview" ? "active" : ""}`}
          onClick={() => setMobileTab("preview")}
          aria-label="Preview mode"
        >
          <svg className="tab-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
            <circle cx="12" cy="12" r="3" />
          </svg>
          <span>Preview</span>
        </button>
      </div>

      <main className="app-main">
        <div
          className={`panel panel-editor ${mobileTab === "edit" ? "active" : ""}`}
        >
          <ResumeEditor
            resume={resume}
            setResume={setResume}
            profession={profession}
            updatePersonal={updatePersonal}
            updateLocation={updateLocation}
            updateHeadline={updateHeadline}
            updateSummary={updateSummary}
            updateTechnicalSkill={updateTechnicalSkill}
            user={user}
          />
        </div>
        <div
          className={`panel panel-preview ${mobileTab === "preview" ? "active" : ""}`}
        >
          <AIScoreWidget
            resume={resume}
            profession={profession}
            analysisResult={analysisResult}
            loading={syncing}
            onUpdateResume={setResume}
            moodOverride={mascotMoodOverride}
          />
          <div className="preview-toolbar">
            <span>Live preview — multi-page pagination enabled</span>
          </div>
          <div className="preview-container" style={{ height: `${((pageCount * 1056) + (pageCount - 1) * 20) * previewScale}px`, overflow: "hidden", width: "100%", position: "relative" }}>
            <div className="preview-wrapper" style={{ transform: `scale(${previewScale})`, transformOrigin: "top center" }}>
              <ResumePreview 
                resume={resume} 
                profession={profession} 
                plan={plan} 
                onPageCountChange={setPageCount} 
                isMobilePreviewActive={mobileTab === "preview"} 
              />
            </div>
          </div>

        </div>
      </main>

      {!user && (
        <div className="guest-warning-bubble-prompt">
          <div className="guest-warning-content">
            <span className="guest-warning-icon">⚠️</span>
            <p className="guest-warning-text">
              <strong>Guest Session:</strong> Edits delete when browser closes.
            </p>
          </div>
          {onNavigateAuth && (
            <button
              type="button"
              className="guest-warning-signin-btn"
              onClick={onNavigateAuth}
            >
              Sign In to Save
            </button>
          )}
        </div>
      )}
    </div>
  );
}

export default Home;
