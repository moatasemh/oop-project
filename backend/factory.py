from facade import SmartClassFacade
from interfaces.repository import IDataRepository
from repositories.pocketbase_repo import PocketBaseRepository
from repositories.pocketbase_schema import PocketBaseSchemaManager
from services.ai_service import AIService
from services.attendance_service import AttendanceService
from services.auth_service import AuthService
from services.course_service import CourseService
from services.demo_seeder import DemoSeeder
from services.github_client import GitHubClient
from services.insights_service import InsightsService
from services.job_store import JobStore
from services.realtime_hub import RealtimeHub
from services.repo_comparison_service import RepoComparisonService
from services.write_queue import WriteQueue
from settings import DEMO_ROSTER_CSV, UPLOADS_DIR, Settings
from strategies.export_strategy import ExcelExportStrategy, MoodleCsvExportStrategy
from strategies.security_strategy import HmacJwtSigner, Pbkdf2PasswordHasher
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
    def build(
        repo: IDataRepository, settings: Settings, hasher: Pbkdf2PasswordHasher | None = None, uploads_dir=UPLOADS_DIR
    ) -> SmartClassFacade:
        """הרכבת המערכת מעל כל מימוש של IDataRepository."""
        hub = RealtimeHub()
        auth = AuthService(repo, hasher or Pbkdf2PasswordHasher(), HmacJwtSigner(settings.jwt_secret))
        courses = CourseService(repo)
        attendance = AttendanceService(
            repo=repo,
            writes=WriteQueue(repo),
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
            device_secret=settings.jwt_secret,
            uploads_dir=uploads_dir,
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
            insights_service=InsightsService(repo, AIService()),
            realtime_hub=hub,
            job_store=JobStore(),
        )
