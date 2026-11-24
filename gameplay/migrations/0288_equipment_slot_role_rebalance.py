"""温和版方案 A 装备槽位分工重塑：武器去防御化、防具减溢出攻属性、饰品与器械副槽温和收敛（不改运势与魂饰）。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from typing import Any

from django.db import migrations

from guests.guest_rules import compute_guest_max_hp

_CALIBRATION_275: Any = import_module("gameplay.migrations.0275_equipment_balance_calibration")
STAT_FIELDS: dict[str, str] = dict(_CALIBRATION_275.STAT_FIELDS)
AFFIXES: tuple[str, ...] = tuple(_CALIBRATION_275.AFFIXES)

EQUIPMENT_STAT_UPDATES: dict[str, dict[str, int]] = {
    "equip_action_beam_glove": {"force": 38, "agility": 14},
    "equip_action_mask": {"hp": 260, "defense": 4, "force": 13, "agility": 13},
    "equip_baguadao": {"hp": 160, "defense": 4, "force": 34, "intellect": 17},
    "equip_baguajing": {"hp": 290, "defense": 13, "force": 12, "intellect": 18, "luck": 14},
    "equip_baihongkui": {"hp": 140, "defense": 10, "force": 3, "troop_capacity": 9},
    "equip_bailongju": {"hp": 190, "defense": 14, "agility": 16, "luck": 18},
    "equip_baiyinzhijiaodoushi": {"hp": 340, "defense": 9, "force": 15, "agility": 10},
    "equip_baoutoukui": {"hp": 170, "defense": 16, "agility": 10},
    "equip_baoweiqiang": {"defense": 3, "force": 7, "troop_capacity": 10},
    "equip_bawangkui": {"hp": 340, "defense": 27, "force": 21, "troop_capacity": 14},
    "equip_bawangqiang": {"hp": 230, "defense": 9, "force": 42, "troop_capacity": 42},
    "equip_biyudao": {"hp": 170, "force": 31, "agility": 7, "luck": 18, "troop_capacity": 18},
    "equip_bumao": {"hp": 90, "defense": 4, "intellect": 6, "agility": 4},
    "equip_bupao": {"hp": 130, "defense": 9, "intellect": 8},
    "equip_businiaoyu": {"hp": 450, "defense": 11, "force": 38, "agility": 11},
    "equip_buxie": {"hp": 70, "defense": 3, "intellect": 3, "agility": 5},
    "equip_caomao": {"hp": 210, "defense": 9, "force": 4},
    "equip_caoxie": {"hp": 170, "defense": 4, "agility": 9},
    "equip_changbian": {"force": 7, "agility": 7, "luck": 4},
    "equip_changgong": {"force": 8, "agility": 5},
    "equip_changjian": {"hp": 100, "force": 12, "intellect": 3, "agility": 2},
    "equip_changqiang": {"hp": 130, "force": 8, "troop_capacity": 13},
    "equip_changshengjian": {"hp": 420, "defense": 23, "intellect": 56, "agility": 17, "troop_capacity": 15},
    "equip_chibiao": {"hp": 170, "defense": 8, "force": 8, "agility": 14},
    "equip_chituma": {"hp": 300, "defense": 16, "force": 30, "agility": 22, "troop_capacity": 33},
    "equip_chixiaojifeng": {"hp": 400, "defense": 10, "force": 36, "agility": 11},
    "equip_chiyoujia": {"hp": 680, "defense": 50, "force": 36, "intellect": 12, "agility": 15, "luck": 15},
    "equip_chiyouzhanxue": {"hp": 220, "defense": 21, "force": 26, "agility": 31, "troop_capacity": 19},
    "equip_chuanguoyuxi": {"hp": 290, "defense": 10, "force": 17, "intellect": 17, "luck": 20, "troop_capacity": 77},
    "equip_chuanyungong": {"force": 29, "agility": 22},
    "equip_cubujia": {"hp": 130, "defense": 10, "troop_capacity": 5},
    "equip_dagoubang": {"hp": 290, "defense": 22, "force": 48, "agility": 16},
    "equip_dakandao": {"hp": 60, "force": 13},
    "equip_dawanma": {"hp": 220, "defense": 10, "agility": 18},
    "equip_dilu": {"hp": 310, "defense": 24, "agility": 12, "luck": 22},
    "equip_diwangkui": {"hp": 430, "defense": 34, "force": 41, "agility": 9, "troop_capacity": 18},
    "equip_duandao": {"hp": 50, "defense": 1, "force": 10, "agility": 2},
    "equip_duanhunbian": {"force": 29, "agility": 15, "luck": 10},
    "equip_duanjian": {"hp": 50, "force": 5, "intellect": 5, "agility": 5},
    "equip_duanmajian": {"force": 17, "agility": 7},
    "equip_duomingfeidao": {"hp": 70, "force": 35, "agility": 17, "luck": 12},
    "equip_duoqinghuan": {"hp": 250, "defense": 13, "force": 38, "intellect": 37, "agility": 6},
    "equip_fangtianhuaji": {"hp": 200, "defense": 7, "force": 48, "agility": 8, "troop_capacity": 64},
    "equip_fanqugong": {"defense": 3, "force": 12, "agility": 5},
    "equip_feiyuan": {"hp": 400, "defense": 10, "intellect": 28, "agility": 12, "luck": 22},
    "equip_feiyukui": {"hp": 300, "defense": 16, "agility": 16},
    "equip_feiyunzui": {"hp": 200, "defense": 10, "intellect": 11, "agility": 18},
    "equip_fenghuangyu": {"hp": 140, "defense": 8, "intellect": 26, "agility": 3, "luck": 14},
    "equip_fenglingguan": {"hp": 340, "defense": 21, "intellect": 27, "agility": 5},
    "equip_fenglingshan": {"hp": 160, "defense": 7, "intellect": 40, "agility": 6, "luck": 14},
    "equip_fengshenbang": {"hp": 300, "defense": 8, "intellect": 44, "agility": 11, "troop_capacity": 39},
    "equip_fengyuzan": {"hp": 90, "intellect": 15, "agility": 8, "luck": 14},
    "equip_fudai": {"hp": 80, "defense": 4, "luck": 16},
    "equip_gangpianxue": {"hp": 170, "defense": 7, "force": 3, "agility": 9},
    "equip_guanxingdeng": {"hp": 300, "intellect": 13, "luck": 18},
    "equip_guiyuanzhu": {"hp": 380, "defense": 14, "luck": 24},
    "equip_hantiekui": {"hp": 280, "defense": 25, "intellect": 13},
    "equip_hanxuebaoma": {"hp": 390, "defense": 18, "agility": 31, "troop_capacity": 18},
    "equip_hanyuejian": {"defense": 7, "force": 30, "agility": 14},
    "equip_heshibi": {"hp": 370, "defense": 22, "intellect": 24, "agility": 9, "luck": 26},
    "equip_housipao": {"hp": 200, "defense": 14, "intellect": 9, "agility": 5},
    "equip_huangbiaoma": {"hp": 130, "defense": 7, "agility": 10},
    "equip_huangjinzhijiaodoushi": {"hp": 390, "defense": 13, "force": 21, "agility": 10},
    "equip_hundunlongpao": {"hp": 560, "defense": 34, "intellect": 50, "agility": 17},
    "equip_hunyuansan": {"hp": 330, "defense": 19, "force": 27, "agility": 3},
    "equip_hupixue": {"hp": 190, "defense": 5, "force": 9, "agility": 11},
    "equip_hushenfu": {"hp": 120, "defense": 13, "force": 6},
    "equip_hutoumao": {"defense": 3, "force": 15, "troop_capacity": 14},
    "equip_huwenkui": {"hp": 210, "defense": 15, "force": 15},
    "equip_huxianjian": {"hp": 180, "defense": 6, "force": 28, "intellect": 45, "agility": 8},
    "equip_huxianpao": {"hp": 350, "defense": 17, "intellect": 22, "agility": 9},
    "equip_huxianxie": {"hp": 230, "defense": 11, "intellect": 24, "agility": 20},
    "equip_huyaxianglian": {"hp": 240, "force": 26, "agility": 4},
    "equip_jianghuling": {"hp": 270, "force": 15, "intellect": 15, "agility": 15, "troop_capacity": 57},
    "equip_jiaodoushitoukui": {"hp": 320, "defense": 26, "force": 16},
    "equip_jiaodoushixiongjia": {"hp": 340, "defense": 25, "force": 13},
    "equip_jiaodoushizhichui": {"hp": 210, "defense": 10, "force": 36},
    "equip_jiaodoushizhixue": {"hp": 170, "defense": 12, "force": 9, "agility": 22},
    "equip_jicibian": {"force": 14, "agility": 4, "luck": 8},
    "equip_jifengxue": {"hp": 140, "defense": 5, "agility": 21},
    "equip_jiguanchuniao": {"hp": 340, "force": 13, "agility": 14},
    "equip_jiguanxiong": {"hp": 390, "defense": 13, "force": 26, "agility": 7},
    "equip_jingtiedao": {"hp": 110, "defense": 2, "force": 19, "agility": 3},
    "equip_jinjingbailongju": {"hp": 250, "defense": 19, "agility": 18, "luck": 24, "troop_capacity": 37},
    "equip_jinlinxue": {"hp": 240, "defense": 16, "force": 13, "agility": 19},
    "equip_jinlun": {"hp": 230, "defense": 10, "force": 47, "intellect": 21, "agility": 7},
    "equip_jinshejian": {"hp": 200, "defense": 15, "force": 37, "agility": 8},
    "equip_jinshezui": {"hp": 150, "force": 35, "intellect": 33, "agility": 19},
    "equip_jinsirujia": {"hp": 460, "defense": 22, "agility": 17, "luck": 24},
    "equip_jiulonggangbian": {"defense": 3, "force": 12, "agility": 9, "luck": 4},
    "equip_jixiemao": {"hp": 340, "force": 15, "intellect": 9, "agility": 9},
    "equip_juanmaochitu": {"hp": 190, "defense": 7, "force": 16, "agility": 20},
    "equip_jueying": {"hp": 300, "defense": 14, "force": 11, "agility": 26},
    "equip_junzijian": {"hp": 160, "defense": 7, "force": 22, "intellect": 34},
    "equip_kaiyangkaijia": {"hp": 400, "defense": 25, "force": 10, "luck": 18},
    "equip_kasukabe_satchel": {"hp": 340, "defense": 18, "agility": 8, "luck": 10},
    "equip_kongquelin": {"hp": 250, "defense": 10, "force": 16, "intellect": 51, "agility": 21, "luck": 18},
    "equip_kuileimuren": {"hp": 280, "defense": 10, "force": 17, "intellect": 17},
    "equip_kuileiren": {"hp": 260, "defense": 10, "intellect": 24, "agility": 11},
    "equip_langyakui": {"hp": 250, "defense": 16, "force": 13, "agility": 10},
    "equip_libiegou": {"hp": 150, "defense": 9, "force": 42, "agility": 14},
    "equip_liekongxue": {"hp": 230, "defense": 10, "force": 23, "agility": 24},
    "equip_lieyandao": {"hp": 130, "force": 43},
    "equip_lingboxie": {"hp": 160, "defense": 7, "agility": 27},
    "equip_linghuzhui": {"hp": 120, "intellect": 19, "agility": 12},
    "equip_lingwenyubi": {"hp": 200, "defense": 10, "intellect": 26},
    "equip_linwenzhanjia": {"hp": 380, "defense": 28, "force": 6},
    "equip_liuyunpei": {"hp": 120, "intellect": 7, "agility": 12, "luck": 15},
    "equip_longdanqiang": {"hp": 170, "defense": 9, "force": 48, "agility": 19, "troop_capacity": 18},
    "equip_longhuangguan": {"hp": 380, "defense": 25, "intellect": 33, "agility": 13, "troop_capacity": 36},
    "equip_longjingzhu": {"hp": 190, "force": 18, "agility": 10, "luck": 16},
    "equip_longlinzhanjia": {"hp": 460, "defense": 29, "force": 26, "agility": 12, "troop_capacity": 23},
    "equip_longwenyupei": {"hp": 160, "defense": 6, "force": 15, "troop_capacity": 33},
    "equip_luopan": {"intellect": 15, "agility": 4, "luck": 5},
    "equip_lvbuzhanxue": {"hp": 230, "defense": 16, "force": 32, "agility": 17},
    "equip_mabuxue": {"hp": 130, "defense": 7, "intellect": 4, "agility": 5},
    "equip_mengguma": {"hp": 200, "defense": 10, "force": 5, "agility": 12, "troop_capacity": 7},
    "equip_mingshejiebian": {"hp": 50, "force": 8, "agility": 5, "luck": 12},
    "equip_mojiajiguanren": {"hp": 400, "defense": 10, "force": 22, "intellect": 22, "agility": 10, "luck": 18},
    "equip_moyuyan": {"hp": 170, "defense": 6, "intellect": 18},
    "equip_muniuliuma": {"hp": 260, "defense": 5, "intellect": 21, "agility": 11, "luck": 16},
    "equip_nichangjian": {"force": 9, "intellect": 30, "agility": 14},
    "equip_nichangwuxie": {"hp": 130, "defense": 4, "intellect": 7, "agility": 18},
    "equip_nichangyuyi": {"hp": 40, "defense": 13, "intellect": 11, "luck": 8},
    "equip_niupibian": {"hp": 30, "force": 10, "agility": 4, "luck": 6},
    "equip_niupimao": {"hp": 90, "defense": 9, "force": 4, "agility": 4},
    "equip_nohara_pan": {"hp": 230, "defense": 13, "force": 28, "agility": 7},
    "equip_panlonggun": {"hp": 390, "defense": 22, "force": 65, "agility": 4, "troop_capacity": 31},
    "equip_pansheqiang": {"force": 14, "agility": 4, "troop_capacity": 18},
    "equip_pofengji": {"force": 21, "agility": 5, "troop_capacity": 13},
    "equip_pojunhufu": {"hp": 210, "force": 20, "agility": 10, "troop_capacity": 48},
    "equip_pojunji": {"hp": 130, "force": 37, "agility": 11, "troop_capacity": 35},
    "equip_pojunkui": {"hp": 290, "defense": 21, "force": 20, "agility": 10, "troop_capacity": 12},
    "equip_pojunxue": {"hp": 160, "defense": 9, "force": 12, "agility": 18, "troop_capacity": 9},
    "equip_pojunzhanjia": {"hp": 440, "defense": 26, "force": 16, "troop_capacity": 17},
    "equip_pozhenqiang": {"hp": 120, "defense": 4, "force": 28, "agility": 7, "troop_capacity": 29},
    "equip_qiankunquan": {"defense": 8, "force": 16, "agility": 10},
    "equip_qiankunshengong": {"hp": 150, "defense": 6, "force": 50, "agility": 26},
    "equip_qiankunzhu": {"hp": 290, "defense": 19, "force": 26, "agility": 8, "luck": 18},
    "equip_qianliju": {"hp": 220, "defense": 12, "agility": 23, "troop_capacity": 9},
    "equip_qilin": {"hp": 370, "defense": 25, "intellect": 22, "agility": 22, "luck": 28},
    "equip_qilindao": {"hp": 300, "defense": 14, "force": 50},
    "equip_qilinjia": {"hp": 420, "defense": 29, "force": 19},
    "equip_qilinkui": {"hp": 340, "defense": 28, "force": 23},
    "equip_qilinxue": {"hp": 240, "defense": 19, "force": 15, "agility": 18},
    "equip_qilinzui": {"hp": 180, "force": 23, "luck": 24},
    "equip_qingcongma": {"hp": 120, "defense": 3, "intellect": 5, "agility": 10},
    "equip_qingji": {"agility": 14, "luck": 12},
    "equip_qinglongdao": {"hp": 300, "defense": 3, "force": 30, "intellect": 25},
    "equip_qinglongjia": {"hp": 300, "defense": 21, "force": 11, "intellect": 13},
    "equip_qinglongkui": {"hp": 280, "defense": 20, "intellect": 16},
    "equip_qinglongxue": {"hp": 170, "defense": 9, "force": 9, "intellect": 9, "agility": 18},
    "equip_qingluan": {"hp": 330, "defense": 16, "intellect": 34, "agility": 31},
    "equip_qingmangjian": {"hp": 100, "defense": 4, "force": 14, "agility": 4},
    "equip_qingshuanglu": {"hp": 260, "defense": 12, "intellect": 21, "agility": 21, "luck": 22},
    "equip_qingtengguan": {"hp": 190, "defense": 11, "intellect": 14},
    "equip_qingtongsuanchou": {"intellect": 15, "luck": 15},
    "equip_qingtongzhijiaodoushi": {"hp": 250, "defense": 7, "force": 10, "agility": 7},
    "equip_qingzhujia": {"hp": 170, "defense": 17, "force": 4, "agility": 8},
    "equip_qingzongma": {"hp": 140, "defense": 5, "agility": 21, "troop_capacity": 9},
    "equip_qixingjian": {"hp": 230, "defense": 13, "force": 21, "intellect": 49, "agility": 7},
    "equip_ruanweijia": {"hp": 600, "defense": 43, "force": 10, "agility": 10},
    "equip_shandianqiulongju": {"hp": 300, "defense": 11, "force": 26, "agility": 37},
    "equip_shangshanfaeling": {"hp": 270, "defense": 18, "force": 35, "agility": 10, "troop_capacity": 27},
    "equip_shanheshejitu": {"hp": 300, "defense": 11, "intellect": 27, "agility": 11, "troop_capacity": 50},
    "equip_shanwenjia": {"hp": 350, "defense": 17, "force": 7},
    "equip_shapijia": {"hp": 170, "defense": 12, "force": 6, "agility": 3},
    "equip_shenbigong": {"force": 14, "agility": 11},
    "equip_shendiao": {"hp": 350, "defense": 19, "force": 32, "agility": 24},
    "equip_shenghuoling": {"hp": 250, "defense": 6, "intellect": 30, "troop_capacity": 48},
    "equip_shengpijia": {"hp": 130, "defense": 10, "force": 3},
    "equip_shenxingxue": {"hp": 320, "defense": 19, "force": 15, "agility": 42},
    "equip_shiro_leash": {"hp": 240, "defense": 11, "force": 4, "luck": 10},
    "equip_shuanghuagong": {"hp": 80, "defense": 7, "force": 35, "agility": 19},
    "equip_shuduanbaijinpao": {"hp": 400, "defense": 20, "force": 20, "agility": 17, "luck": 16},
    "equip_shufazijinkuan": {"hp": 320, "defense": 17, "force": 35, "agility": 11},
    "equip_shushengzhesan": {"force": 4, "intellect": 21, "luck": 10},
    "equip_suoyi": {"hp": 80, "defense": 9, "force": 4, "agility": 4},
    "equip_suozijia": {"hp": 250, "defense": 17, "agility": 7},
    "equip_taiqingyuce": {"hp": 270, "defense": 11, "intellect": 40, "agility": 12, "luck": 18},
    "equip_taixudiguan": {"hp": 430, "defense": 32, "intellect": 48, "agility": 16, "troop_capacity": 18},
    "equip_tanmunianzhu": {"defense": 4, "force": 4, "intellect": 11, "luck": 10, "troop_capacity": 10},
    "equip_taomujian": {"hp": 50, "defense": 9, "intellect": 14},
    "equip_taomupai": {"defense": 11, "intellect": 4, "luck": 10},
    "equip_taotieding": {"hp": 390, "defense": 13, "force": 16, "intellect": 21, "luck": 14},
    "equip_tatianxue": {"hp": 300, "defense": 12, "force": 30, "agility": 33},
    "equip_taxuema": {"defense": 4, "agility": 20, "luck": 12},
    "equip_tayunxue": {"hp": 100, "defense": 2, "intellect": 11, "agility": 16},
    "equip_tiancanbaoyi": {"hp": 440, "defense": 26, "agility": 15},
    "equip_tianjidaopao": {"hp": 400, "defense": 18, "intellect": 37, "agility": 8, "troop_capacity": 7},
    "equip_tianjiguan": {"hp": 300, "defense": 18, "intellect": 29, "agility": 12},
    "equip_tianjikaijia": {"hp": 420, "defense": 23, "intellect": 28, "agility": 5},
    "equip_tianjilu": {"hp": 230, "defense": 12, "intellect": 28, "agility": 18, "troop_capacity": 7},
    "equip_tianjiluopan": {"intellect": 19, "agility": 4, "luck": 18},
    "equip_tianjiyupei": {"hp": 170, "intellect": 26, "agility": 9, "troop_capacity": 26},
    "equip_tianjizhang": {"hp": 220, "defense": 10, "intellect": 45, "agility": 13},
    "equip_tianquankaijia": {"hp": 590, "defense": 43, "troop_capacity": 12},
    "equip_tianshukaijia": {"hp": 610, "defense": 34, "force": 12},
    "equip_tianxuankaijia": {"hp": 350, "defense": 21, "force": 33, "agility": 3},
    "equip_tianyamingyuedao": {"hp": 170, "defense": 10, "force": 53, "agility": 8, "luck": 24},
    "equip_tianyinguqin": {"hp": 220, "intellect": 35, "agility": 14},
    "equip_tiegugun": {"hp": 80, "defense": 10, "force": 15},
    "equip_tiehufu": {"hp": 150, "defense": 11, "luck": 10},
    "equip_tiejian": {"defense": 3, "force": 13},
    "equip_tietaigong": {"defense": 3, "force": 10, "agility": 8},
    "equip_tiexianjia": {"hp": 270, "defense": 14, "force": 9, "troop_capacity": 7},
    "equip_tieyekui": {"hp": 190, "defense": 14, "force": 9},
    "equip_tongchangdao": {"hp": 130, "defense": 6, "force": 16, "intellect": 3},
    "equip_tongchanjiguan": {"hp": 170, "force": 10, "intellect": 4, "agility": 10},
    "equip_tongjing": {"hp": 190, "defense": 11, "intellect": 4},
    "equip_tongling": {"agility": 5, "luck": 16},
    "equip_tongshanchui": {"hp": 150, "defense": 6, "force": 22},
    "equip_tulongdao": {"hp": 380, "defense": 4, "force": 66},
    "equip_tuwujian": {"hp": 180, "defense": 6, "force": 72, "intellect": 10, "agility": 14},
    "equip_wujinjia": {"hp": 330, "defense": 22, "force": 18},
    "equip_wujixingxue": {"hp": 330, "defense": 19, "intellect": 35, "agility": 36, "troop_capacity": 14},
    "equip_wuqiaojian": {"hp": 100, "force": 51, "agility": 11, "troop_capacity": 16},
    "equip_wuzhuima": {"hp": 300, "defense": 16, "force": 30, "agility": 15},
    "equip_xiaolifeidao": {"hp": 100, "force": 33, "agility": 32, "luck": 16},
    "equip_xiaomaolv": {"hp": 70, "defense": 4, "agility": 9, "luck": 6},
    "equip_xiaoweichangjian": {"hp": 60, "force": 39, "troop_capacity": 23},
    "equip_xiaoweichangxue": {"hp": 170, "defense": 12, "force": 4, "agility": 18, "troop_capacity": 9},
    "equip_xiaoweikaijia": {"hp": 340, "defense": 22, "force": 7, "troop_capacity": 17},
    "equip_xiaoweitoukui": {"hp": 300, "defense": 19, "force": 14, "troop_capacity": 13},
    "equip_xiaoxingjiguanshu": {"hp": 340, "force": 10, "agility": 10},
    "equip_xiliangma": {"hp": 150, "defense": 4, "force": 6, "agility": 22},
    "equip_xingluoshan": {"intellect": 34, "luck": 15},
    "equip_xingshashouchuan": {"hp": 140, "defense": 6, "intellect": 13, "luck": 18},
    "equip_xiuhuazhen": {"hp": 130, "force": 31, "agility": 26},
    "equip_xuanbinggong": {"defense": 8, "force": 24, "agility": 18},
    "equip_xuanjiazhanbao": {"hp": 280, "defense": 19, "intellect": 15, "agility": 8},
    "equip_xuanjiazhanju": {"hp": 260, "defense": 19, "force": 14, "agility": 16, "troop_capacity": 26},
    "equip_xuanmingdeng": {"hp": 240, "defense": 10, "intellect": 39, "agility": 9},
    "equip_xuantiechongjian": {"hp": 350, "defense": 22, "force": 80},
    "equip_xuantiejia": {"hp": 460, "defense": 19},
    "equip_xuantiejie": {"hp": 250, "defense": 12, "force": 13},
    "equip_xuantiekui": {"hp": 300, "defense": 28, "force": 7},
    "equip_xuanwuchui": {"hp": 340, "defense": 20, "force": 37},
    "equip_xuanwujia": {"hp": 470, "defense": 34, "intellect": 15},
    "equip_xuanwujigui": {"hp": 390, "defense": 16, "force": 12, "agility": 9},
    "equip_xuanwukui": {"hp": 390, "defense": 34, "intellect": 17},
    "equip_xuanwuxue": {"hp": 350, "defense": 27, "agility": 17},
    "equip_xuanwuyufu": {"hp": 400, "defense": 29, "intellect": 20},
    "equip_xuanyuanjian": {"hp": 320, "defense": 13, "force": 58, "intellect": 23, "agility": 13, "troop_capacity": 33},
    "equip_xuedao": {"hp": 260, "force": 56, "agility": 12},
    "equip_xueyuzhuo": {"hp": 270, "force": 16, "troop_capacity": 18},
    "equip_yangpixue": {"hp": 100, "defense": 2, "force": 3, "agility": 7},
    "equip_yanlingmao": {"hp": 170, "defense": 12, "agility": 13},
    "equip_yanyuxue": {"hp": 120, "defense": 5, "force": 3, "agility": 14},
    "equip_yaoguangkaijia": {"hp": 380, "defense": 21, "force": 7, "agility": 15},
    "equip_yemankandao": {"force": 34},
    "equip_yemantoukie": {"hp": 130, "defense": 8, "force": 15},
    "equip_yingxingxue": {"hp": 190, "defense": 3, "force": 6, "intellect": 7, "agility": 27},
    "equip_yiqiyaopai": {"hp": 80, "defense": 4, "force": 15, "troop_capacity": 16},
    "equip_yitianjian": {"hp": 320, "defense": 14, "force": 55, "intellect": 30, "agility": 13, "troop_capacity": 11},
    "equip_youxiaxue": {"hp": 190, "defense": 4, "force": 7, "agility": 19},
    "equip_yuanyangdao": {"hp": 270, "force": 47, "intellect": 31, "agility": 11},
    "equip_yuanyuewandao": {"hp": 290, "defense": 7, "force": 55, "intellect": 21, "agility": 30},
    "equip_yuhengkaijia": {"hp": 470, "defense": 29, "force": 18, "intellect": 18},
    "equip_yulindin": {"hp": 220, "defense": 10, "force": 1, "agility": 3},
    "equip_yunwenfayi": {"hp": 360, "defense": 13, "intellect": 25},
    "equip_yunwenkui": {"hp": 300, "defense": 16, "intellect": 24},
    "equip_yupei": {"hp": 140, "defense": 5, "troop_capacity": 26},
    "equip_yuxiao": {"hp": 200, "intellect": 56, "agility": 17},
    "equip_zaohongma": {"hp": 30, "defense": 3, "force": 3, "agility": 8},
    "equip_zhaohuangfeidian": {"hp": 260, "defense": 12, "force": 19, "agility": 26},
    "equip_zhaoyaojing": {"hp": 240, "force": 16, "luck": 15},
    "equip_zhaoyeyushizi": {"hp": 210, "defense": 10, "force": 9, "agility": 23, "troop_capacity": 11},
    "equip_zhenyuechui": {"hp": 280, "defense": 16, "force": 24},
    "equip_zhoutianxingpan": {"hp": 160, "defense": 21, "agility": 11, "luck": 32},
    "equip_zhubiankui": {"hp": 260, "defense": 13},
    "equip_zhuidian": {"hp": 210, "defense": 5, "force": 8, "agility": 24},
    "equip_zhuifengxue": {"hp": 140, "defense": 5, "force": 6, "agility": 22},
    "equip_zhujian": {"hp": 80, "intellect": 18, "troop_capacity": 10},
    "equip_zhurixue": {"hp": 170, "defense": 14, "agility": 33},
    "equip_zhuxianjian": {"hp": 300, "defense": 9, "intellect": 82, "agility": 19},
    "equip_zhuyelu": {"hp": 140, "defense": 9, "agility": 19},
    "equip_zhuyuye": {"hp": 240, "defense": 16, "force": 14, "luck": 16},
    "equip_zijinhulu": {"hp": 250, "defense": 17, "intellect": 32, "agility": 7},
    "equip_ziweiruanjian": {"hp": 130, "force": 37, "intellect": 16, "agility": 20},
}


def merge_stat_payload(existing_payload: Any, new_stats: dict[str, int]) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(existing_payload) if isinstance(existing_payload, dict) else {}
    for stat in STAT_FIELDS:
        merged.pop(stat, None)
    for stat, value in new_stats.items():
        merged[stat] = int(value)
    return merged


def apply_equipment_slot_role_rebalance(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Manor = apps.get_model("gameplay", "Manor")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    GearItem = apps.get_model("guests", "GearItem")
    Guest = apps.get_model("guests", "Guest")

    # 保持统一锁序：庄园 -> 模板 -> 门客装备 -> 门客（严禁触碰灵魂容器饰品 soulorn_*）。
    list(Manor.objects.using(database).select_for_update().order_by("pk").values_list("pk", flat=True))

    bases: dict[str, Any] = {}
    payloads: dict[str, dict[str, Any]] = {}
    for item in (
        ItemTemplate.objects.using(database).select_for_update().filter(key__in=EQUIPMENT_STAT_UPDATES).order_by("pk")
    ):
        payload = merge_stat_payload(item.effect_payload, EQUIPMENT_STAT_UPDATES[item.key])
        if item.effect_payload != payload:
            item.effect_payload = payload
            item.save(using=database, update_fields=["effect_payload"])
        bases[item.key] = item
        payloads[item.key] = payload

    limit = ItemTemplate._meta.get_field("key").max_length or 50
    variants = {
        _CALIBRATION_275._affix_key(key, affix, limit): (base, affix)
        for key, base in bases.items()
        for affix in AFFIXES
    }
    for key, (base, affix) in variants.items():
        payloads[key] = _CALIBRATION_275._affix_payload(base, affix)

    for item in ItemTemplate.objects.using(database).select_for_update().filter(key__in=variants).order_by("pk"):
        payload = payloads[item.key]
        if item.effect_payload != payload:
            item.effect_payload = payload
            item.save(using=database, update_fields=["effect_payload"])

    changes: dict[int, tuple[Any, dict[str, int]]] = {}
    for template in GearTemplate.objects.using(database).select_for_update().filter(key__in=payloads).order_by("pk"):
        payload = payloads[template.key]
        stats = {stat: int(payload[stat]) for stat in STAT_FIELDS if stat in payload}
        if template.extra_stats != stats:
            changes[template.pk] = (template, stats)

    if not changes:
        return

    affected_gears = list(
        GearItem.objects.using(database)
        .select_for_update()
        .filter(template_id__in=changes, guest_id__isnull=False)
        .order_by("pk")
    )
    guest_ids = {gear.guest_id for gear in affected_gears}
    guests: dict[int, Any] = {
        guest.pk: guest
        for guest in Guest.objects.using(database)
        .select_for_update()
        .filter(pk__in=guest_ids)
        .select_related("template")
        .order_by("pk")
    }
    was_full_hp = {pk: int(guest.current_hp) >= compute_guest_max_hp(guest) for pk, guest in guests.items()}
    updates: dict[int, set[str]] = {pk: set() for pk in guests}

    for gear in affected_gears:
        guest = guests[gear.guest_id]
        template, new_stats = changes[gear.template_id]
        old_stats = template.extra_stats or {}
        for stat, field in STAT_FIELDS.items():
            delta = new_stats.get(stat, 0) - int(old_stats.get(stat, 0))
            if delta:
                setattr(guest, field, max(0, int(getattr(guest, field)) + delta))
                updates[guest.pk].add(field)

    for template, new_stats in changes.values():
        template.extra_stats = new_stats
        template.save(using=database, update_fields=["extra_stats"])

    for pk, guest in guests.items():
        maximum_hp = compute_guest_max_hp(guest)
        if was_full_hp[pk] and int(guest.current_hp) != maximum_hp:
            guest.current_hp = maximum_hp
            updates[pk].add("current_hp")
        elif int(guest.current_hp) > maximum_hp:
            guest.current_hp = maximum_hp
            updates[pk].add("current_hp")
        if updates[pk]:
            guest.save(using=database, update_fields=sorted(updates[pk]))


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0287_equipment_tier_and_standalone_rebalance"),
    ]

    operations = [
        migrations.RunPython(
            apply_equipment_slot_role_rebalance,
            migrations.RunPython.noop,
            atomic=True,
        ),
    ]
