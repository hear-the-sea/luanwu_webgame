from django.core.management.base import BaseCommand
from django.db import transaction

from gameplay.models import WorkTemplate


class Command(BaseCommand):
    help = "初始化工作模板数据"

    def add_arguments(self, parser):
        parser.add_argument(
            "--update-existing", action="store_true", help="按 key 更新官方工作配置，保留正在进行的打工记录。"
        )

    @transaction.atomic
    def handle(self, *args, **options):
        if WorkTemplate.objects.exists() and not options.get("update_existing"):
            self.stdout.write(self.style.WARNING("工作模板数据已存在，跳过初始化"))
            return

        works = [
            # 初级工作区（2小时 = 7200秒）
            WorkTemplate(
                key="jiulou",
                name="酒楼",
                description="城中酒楼生意兴隆，正在招募脚程麻利的跑堂伙计，负责传菜待客。",
                tier="junior",
                required_level=3,
                required_force=0,
                required_intellect=0,
                required_defense=0,
                required_agility=30,
                reward_silver=1500,
                work_duration=7200,
                display_order=1,
            ),
            WorkTemplate(
                key="yiguan",
                name="医馆",
                description="老字号济世堂招募辨药学徒，负责识别药材并抄录药方。",
                tier="junior",
                required_level=5,
                required_force=0,
                required_intellect=45,
                required_defense=0,
                required_agility=0,
                reward_silver=2100,
                work_duration=7200,
                display_order=2,
            ),
            WorkTemplate(
                key="yizhan",
                name="驿站",
                description="驿站招募递送使者，需要往返传递官府文书并为来往官员更换驿马。",
                tier="junior",
                required_level=7,
                required_force=0,
                required_intellect=0,
                required_defense=0,
                required_agility=42,
                reward_silver=2700,
                work_duration=7200,
                display_order=3,
            ),
            WorkTemplate(
                key="shuyuan",
                name="书院",
                description="书院招募助教，协助讲授经义、批阅课业并整理藏书。",
                tier="junior",
                required_level=9,
                required_force=0,
                required_intellect=60,
                required_defense=0,
                required_agility=0,
                reward_silver=3300,
                work_duration=7200,
                display_order=4,
            ),
            WorkTemplate(
                key="chaguan",
                name="茶馆",
                description="茶馆招募知晓典故的说书人，午后为茶客评讲市井见闻与传奇故事。",
                tier="junior",
                required_level=11,
                required_force=0,
                required_intellect=70,
                required_defense=0,
                required_agility=0,
                reward_silver=3900,
                work_duration=7200,
                display_order=5,
            ),
            WorkTemplate(
                key="matou",
                name="码头",
                description="码头商船往来繁忙，招募力气充足的搬运工装卸大宗货物。",
                tier="junior",
                required_level=13,
                required_force=80,
                required_intellect=0,
                required_defense=0,
                required_agility=0,
                reward_silver=4500,
                work_duration=7200,
                display_order=6,
            ),
            # 中级工作区（3小时 = 10800秒）
            WorkTemplate(
                key="wuguan",
                name="武馆",
                description="城中武馆招募陪练，需要一定武艺基础。",
                tier="intermediate",
                required_level=20,
                required_force=120,
                required_intellect=0,
                required_defense=0,
                required_agility=0,
                reward_silver=7500,
                work_duration=10800,
                display_order=1,
            ),
            WorkTemplate(
                key="shanghang",
                name="商行",
                description="大型商行招募账房和伙计，需要处理复杂账目。",
                tier="intermediate",
                required_level=25,
                required_force=0,
                required_intellect=125,
                required_defense=0,
                required_agility=0,
                reward_silver=9000,
                work_duration=10800,
                display_order=2,
            ),
            WorkTemplate(
                key="guanfu",
                name="官府",
                description="地方官府招募文书兼巡查，既要处理政务卷宗，也要及时走访传令。",
                tier="intermediate",
                required_level=20,
                required_force=0,
                required_intellect=110,
                required_defense=0,
                required_agility=70,
                reward_silver=10500,
                work_duration=10800,
                display_order=3,
            ),
            WorkTemplate(
                key="qianzhuang",
                name="钱庄",
                description="城中钱庄招募账房兼押库，既要核算账目，也要守护库房财货。",
                tier="intermediate",
                required_level=25,
                required_force=0,
                required_intellect=130,
                required_defense=100,
                required_agility=0,
                reward_silver=12000,
                work_duration=10800,
                display_order=4,
            ),
            # 高级工作区（4小时 = 14400秒）
            WorkTemplate(
                key="biaoju",
                name="镖局",
                description="城中镖局扩大规模，招募武艺扎实、能守住阵脚的镖师押运货物。",
                tier="senior",
                required_level=45,
                required_force=210,
                required_intellect=0,
                required_defense=120,
                required_agility=0,
                reward_silver=16000,
                work_duration=14400,
                display_order=1,
            ),
            WorkTemplate(
                key="jingwumeng",
                name="精武盟",
                description="精武盟招募身手迅捷的武者，执行跨地追缉与护送任务。",
                tier="senior",
                required_level=50,
                required_force=230,
                required_intellect=0,
                required_defense=0,
                required_agility=120,
                reward_silver=19000,
                work_duration=14400,
                display_order=2,
            ),
            WorkTemplate(
                key="shenfengyi",
                name="神风驿",
                description="神风驿招募耐力与脚程兼备的急递使，昼夜兼程送达最高等级情报。",
                tier="senior",
                required_level=45,
                required_force=0,
                required_intellect=0,
                required_defense=130,
                required_agility=180,
                reward_silver=22000,
                work_duration=14400,
                display_order=3,
            ),
            WorkTemplate(
                key="guozijian",
                name="国子监",
                description="国子监招募博学敏锐的助教，负责讲学、校勘典籍并传递教务文书。",
                tier="senior",
                required_level=50,
                required_force=0,
                required_intellect=220,
                required_defense=0,
                required_agility=100,
                reward_silver=25000,
                work_duration=14400,
                display_order=4,
            ),
        ]

        if options.get("update_existing"):
            fields = [
                field.name
                for field in WorkTemplate._meta.concrete_fields
                if field.name not in {"id", "key", "created_at", "updated_at"}
            ]
            for work in works:
                WorkTemplate.objects.update_or_create(
                    key=work.key,
                    defaults={field: getattr(work, field) for field in fields},
                )
        else:
            WorkTemplate.objects.bulk_create(works)

        self.stdout.write(self.style.SUCCESS(f"成功创建 {len(works)} 个工作模板"))
        self.stdout.write(self.style.SUCCESS("初级工作区: 6个工作"))
        self.stdout.write(self.style.SUCCESS("中级工作区: 4个工作"))
        self.stdout.write(self.style.SUCCESS("高级工作区: 4个工作"))
