import time

from facade import SmartClassFacade
from interfaces.repository import IDataRepository
from repositories.pocketbase_repo import PocketBaseRepository
from repositories.pocketbase_schema import PocketBaseSchemaManager
from services.ai_service import AIService
from services.analytics_service import AnalyticsService
from services.anti_cheat_service import AntiCheatService
from services.attendance_service import AttendanceService
from services.auth_service import AuthService
from services.challenge_service import ChallengeService
from services.confusion_pulse_service import ConfusionPulseService
from services.course_service import CourseService
from services.demo_seeder import DemoSeeder
from services.feedback_service import FeedbackService
from services.github_client import GitHubClient
from services.insights_service import InsightsService
from services.job_store import JobStore
from services.rate_limiter import SlidingWindowRateLimiter
from services.realtime_hub import RealtimeHub
from services.repo_comparison_service import RepoComparisonService
from services.sandbox_service import (
    RESETS_PER_MINUTE, SANDBOX_LECTURER_ID, SANDBOX_TTL_S, SandboxService,
)
from services.session_pulse import SessionPulse
from services.student_presence import StudentPresenceService
from services.write_queue import WriteQueue
from settings import DEMO_ROSTER_CSV, UPLOADS_DIR, Settings
from strategies.anti_cheat.device_collusion import DeviceCollusionStrategy
from strategies.anti_cheat.headcount_audit import HeadcountAuditStrategy
from strategies.anti_cheat.live_challenge import LiveChallengeStrategy
from strategies.anti_cheat.network_colocation import ClientNetwork, NetworkCoLocationStrategy
from strategies.anti_cheat.presence_engagement import PresenceEngagementStrategy
from strategies.anti_cheat.rolling_qr import RollingQRStrategy
from strategies.brief_strategy import GeminiBriefStrategy, RuleBasedBriefStrategy
from strategies.export_strategy import ExcelExportStrategy, MoodleCsvExportStrategy
from strategies.security_strategy import HmacJwtSigner, HmacStudentPassSigner, Pbkdf2PasswordHasher
from strategies.similarity_strategy import TokenShingleSimilarity
from strategies.suspicion_strategy import SmartRatioSuspicionStrategy
from strategies.vision_strategy import GeminiVisionStrategy, MockHeadcountStrategy


class SystemFactory:
    """מחלקת הרכבת התלויות (Composition Root): המקום היחיד שבו נבחרים מימושים קונקרטיים."""

    @classmethod
    def bootstrap(cls) -> SmartClassFacade:
        """הרכבה לסביבת ריצה: מכין ונועל את מסד הנתונים לפני שהשרת מקבל בקשות."""
        settings = Settings.from_env()
        repo = PocketBaseRepository(
            base_url=settings.pocketbase_url,
            admin_email=settings.pb_admin_email,
            admin_password=settings.pb_admin_password,
        )
        PocketBaseSchemaManager(repo).bootstrap()
        return cls.build(repo, settings)

    @staticmethod
    def build_anti_cheat(
        writes: WriteQueue, hub: RealtimeHub, secret: str, trusted_proxies: str, clock=time.time
    ) -> AntiCheatService:
        """אות חדש למנוע האמון: מחלקה שמממשת IAntiCheatSignalStrategy, ושורה אחת ברשימה הזו."""
        rolling_qr = RollingQRStrategy(secret)
        return AntiCheatService(
            writes=writes,
            hub=hub,
            stages=[
                [rolling_qr, DeviceCollusionStrategy(), NetworkCoLocationStrategy(), PresenceEngagementStrategy()],
                [LiveChallengeStrategy()],
            ],
            headcount_audit=HeadcountAuditStrategy(),
            rolling_qr=rolling_qr,
            client_network=ClientNetwork(secret, trusted_proxies),
            clock=clock,
        )

    @classmethod
    def build(
        cls,
        repo: IDataRepository,
        settings: Settings,
        hasher: Pbkdf2PasswordHasher | None = None,
        uploads_dir=UPLOADS_DIR,
        clock=time.time,
    ) -> SmartClassFacade:
        """הרכבת המערכת מעל כל מימוש של IDataRepository."""
        hub = RealtimeHub()
        writes = WriteQueue(repo)
        passes = HmacStudentPassSigner(settings.jwt_secret)
        anti_cheat = cls.build_anti_cheat(writes, hub, settings.jwt_secret, settings.trusted_proxies, clock)
        auth = AuthService(repo, hasher or Pbkdf2PasswordHasher(), HmacJwtSigner(settings.jwt_secret))
        courses = CourseService(repo)
        attendance = AttendanceService(
            repo=repo,
            writes=writes,
            hub=hub,
            headcount_strategy=(
                MockHeadcountStrategy(fixed_count=20) if settings.use_mock_ai
                else GeminiVisionStrategy(api_key=settings.gemini_api_key)
            ),
            suspicion_strategy=SmartRatioSuspicionStrategy(),
            export_strategies={
                "xlsx": ExcelExportStrategy(uploads_dir),
                "csv": MoodleCsvExportStrategy(),
            },
            anti_cheat=anti_cheat,
            device_secret=settings.jwt_secret,
            uploads_dir=uploads_dir,
        )
        challenges = ChallengeService(attendance, anti_cheat, writes, hub)
        confusion = ConfusionPulseService(attendance, hub, clock)
        ai = AIService(settings.gemini_api_key)
        feedback = FeedbackService(
            repo=repo,
            attendance=attendance,
            writes=writes,
            hub=hub,
            ai_brief=GeminiBriefStrategy(ai),
            fallback_brief=RuleBasedBriefStrategy(),
            secret=settings.jwt_secret,
            clock=clock,
        )
        sandbox = SandboxService(
            auth=auth,
            courses=courses,
            attendance=attendance,
            anti_cheat=anti_cheat,
            challenges=challenges,
            # מפתח נגזר: טוקן הדגמה לעולם אינו עובר את אימות המרצים, ולהפך
            tokens=HmacJwtSigner(f"sandbox-token:{settings.jwt_secret}", ttl_s=SANDBOX_TTL_S, clock=clock),
            client_network=ClientNetwork(settings.jwt_secret, settings.trusted_proxies),
            limiter=SlidingWindowRateLimiter(RESETS_PER_MINUTE, window_s=60, clock=clock),
            clock=clock,
        )
        if settings.seed_demo:
            DemoSeeder(auth, courses, DEMO_ROSTER_CSV).seed_if_empty()

        return SmartClassFacade.configure(
            auth_service=auth,
            course_service=courses,
            attendance_service=attendance,
            comparison_service=RepoComparisonService(
                repo=repo,
                github_client=GitHubClient(),
                similarity_strategy=TokenShingleSimilarity(k=6),
            ),
            insights_service=InsightsService(repo, ai),
            realtime_hub=hub,
            job_store=JobStore(),
            anti_cheat_service=anti_cheat,
            challenge_service=challenges,
            presence_service=StudentPresenceService(attendance, anti_cheat, challenges, feedback, passes, hub),
            session_pulse=SessionPulse(attendance, anti_cheat, confusion, hub),
            confusion_service=confusion,
            feedback_service=feedback,
            analytics_service=AnalyticsService(repo, writes, hidden_lecturer_id=SANDBOX_LECTURER_ID),
            student_passes=passes,
            sandbox_service=sandbox,
        )
