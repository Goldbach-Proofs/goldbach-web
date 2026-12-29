"""Reading targets for unfinished first-edition work. Never rewrite signed task records."""

# These are cross-checks, not claims that v2 contains an equivalent lemma.
OPEN_TARGETS = {
    "GlobalFunctionFieldPlace": (
        "第 7 页，设定 2.1(1)",
        "把闭点接到赋值环和剩余域，给出地方次数。优先解锁完备化、几乎处处为单位和阿代尔环。"),
    "FunctionFieldLocalFields": (
        "第 7–8 页，设定 2.1(1)、(3)",
        "从闭点构造完备域和局部整数环，核对一致化元、剩余域大小和局部拓扑，为整模型提供接口。"),
    "SphericalHeckeTensor": (
        "第 8 页，设定 2.1(4)；第 391 页，式 (25.11)",
        "用有限支集张量积统一各位点的球面特征标，核对限制相容性，确保匹配覆盖全部输入良好位点。"),
    "ResidueDegreeChange": (
        "第 7–8 页，设定 2.1(1)、(4)",
        "核对常数域扩张下剩余次数和正平方根的换算，使局部归一化与几何 Frobenius 的次数一致。"),
    "UnitaryParameterExtension": (
        "第 64 页，设定 7.1；第 104 页，定理 9.9",
        "核对指数二子群上的延拓与带符号配对，明确酉群分支所需的共轭、符号和唯一性条件。"),
    "UnitAtAlmostAllPlaces": (
        "第 7 页，设定 2.1(1)",
        "证明非零全局元素在几乎所有地方都是单位，用于受限直积的对角嵌入。此处的有限例外不适用于定理 1.2。"),
    "GeometricInertiaControl": (
        "第 9 页，设定 2.1(6)；第 391 页，定理 1.3 的证明",
        "由开正规子群控制惯性例外集，核对参数非分歧域为非空开集所需的拓扑条件。"),
    "FrobeniusCosetDescent": (
        "第 15–16 页，命题 2.5；第 391 页，式 (25.11)",
        "在惯性作用平凡的地方证明余循环下降与 Frobenius 提升无关性，使转移后的共轭类良定义。"),
    "WeilTwistNormalization": (
        "第 9 页，设定 2.1(6)–(7)；第 16–17 页，命题 2.6",
        "分离 Weil 参数的中心次数扭转，核对几何核不变、有限像和唯一性需要的假设。"),
    "FunctionFieldAdeleRing": (
        "第 7–8 页，设定 2.1(1)、(3)；第 13 页，命题 2.4",
        "从局部完备化和几乎处处为单位构造阿代尔受限直积，给出全局元素及单位的对角嵌入。"),
    "SphericalConstituentUniqueness": (
        "第 8 页，设定 2.1(4)；第 12–13 页，引理 2.3",
        "核对球面子商的唯一性和固定向量判据，使选取局部成分时保留指定的 Hecke 特征标。"),
    "DualCenterNormTwist": (
        "第 9 页，设定 2.1(7)；第 13–15 页，命题 2.4",
        "把次数同态与对偶中心的余特征标接起来，核对扭转在映射下的相容性及归一化方向。"),
    "FrobeniusCosetSemisimplicity": (
        "第 8–9 页，设定 2.1(5)–(6)；第 15–16 页，命题 2.5",
        "结合半直积幂公式与线性算子判据，核对 Frobenius 陪集代表的半单性和有限作用假设。"),
    "UnipotentCocycleConjugacy": (
        "第 16–17 页，命题 2.6",
        "核对幂幺核上余循环的共轭消去步骤，明确何时能把参数移到所需的约化子群。"),
    "FiniteIndexCompleteReducibility": (
        "第 10–11 页，引理 2.2；第 64 页，设定 7.1",
        "核对有限指数正规子群上的完全可约性如何传递，标明平均所需的特征和指数条件。"),
    "ParabolicInductionSection": (
        "第 12–13 页，引理 2.3(1)、(3)",
        "从 Iwasawa 分解构造归一化抛物诱导的截面，核对紧子群固定向量的求值同构。"),
    "ParabolicScalarRealization": (
        "第 12–13 页，引理 2.3；第 27 页，命题 3.7",
        "对照归一化诱导的变换律，核对标量实现的单射性与模特征因子。"),
    "WeilContinuousExtension": (
        "第 9 页，设定 2.1(6)；第 16–17 页，命题 2.6",
        "区分 Weil 群与基本群上的连续性，核对何时能把几何核上的数据唯一延拓到射影有限群。"),
    "FiniteQuotientParameterLift": (
        "第 16–17 页，命题 2.6–2.7；第 24–25 页，§3",
        "分开有限商部分与次数扭转，核对半直积参数重构后在核上的限制公式。"),
    "CommutingAlgebraTensorFactor": (
        "第 20–27 页，§3；第 384–385 页，等型分量",
        "核对由交换作用提取局部不可约因子的条件，明确在哪一步需要张量积分解及维数假设。"),
    "GeneralizedEigenFiltration": (
        "第 9–10 页，设定 2.1(8)；第 388 页，§25",
        "对交换算子族构造广义特征过滤，核对取核与抽取目标特征分量所需的有限性条件。"),
    "ParabolicInductionStages": (
        "第 12–13 页，引理 2.3；第 27 页，命题 3.7",
        "核对分阶段诱导与一次诱导的互逆映射，检查模特征标乘法和归一化。"),
    "AbelianCharacterDescent": (
        "第 9 页，设定 2.1(7)；第 14 页，命题 2.4 的证明",
        "把交换群特征标的下降和有限指数延拓分开核对，说明取根、核与非分歧条件。"),
    "HeckeAdjointAnnihilator": (
        "第 9–10 页，设定 2.1(8)；第 388 页，§25",
        "核对零化理想、非零特征商和对偶联合特征向量的关系，区分 Hecke 代数与所需的算子代数。"),
    "RestrictedProductLevelSplit": (
        "第 8–10 页，设定 2.1(3)、(8)–(9)",
        "把一个地方与其余地方的水平子群分开，核对受限直积的开紧性和远离该点的有限指数。"),
    "AsaiSignInvolution": (
        "第 64 页，设定 7.1(3)–(4)",
        "核对 Asai 对合的两个符号空间与配对的对应，明确符号二分使用的系数条件。"),
    "OrbitProjectorIso": (
        "第 9–10 页，设定 2.1(8)；第 388 页，§25",
        "核对轨道和上投影的像及其与水平不变向量的相容性，指明实际使用的特征分量。"),
    "InversionScalarCocycle": (
        "第 64 页，设定 7.1(3)–(4)",
        "在二次扩张分支核对反演作用的标量余循环，列出用平方根消去余循环的条件。"),
    "CentralSemidirectLift": (
        "第 20–25 页，§3 的中心核与有限商",
        "核对沿中心商逐层提升半直积数据的条件，区分共轭修正与一阶上同调障碍。"),
    "CentralIsogenyAmalgam": (
        "第 20–21 页，命题 3.3 及其证明",
        "对照中心同源，核对商群下降所需的中心核、水平不变性和尖点条件。"),
    "DominantWeightPairing": (
        "第 125–127 页，引理 11.1–11.2",
        "核对基本权与余权配对给出的界，说明用哪些根系假设推出有限性。"),
    "E6OppositionRootLattice": (
        "第 125–127 页，§11；第 389 页，定理 25.5",
        "核对 E₆ 图作用下根轨道的格与奇偶性，分清分裂与扭曲情形所需的根数据。"),
    "RegularRepresentationTwist": (
        "第 348 页，§22 的正则表示",
        "核对有限群正则表示在扭转下的分裂，说明分量群作用与原声明的对应。"),
    "RegularSummandShift": (
        "第 348 页，§22 的正则表示",
        "核对正则表示各直和项上的移位，特别检查 Frobenius 作用方向及循环指标。"),
    "IsotypicMultiplicityIndicator": (
        "第 384–385 页，§25 的等型分解",
        "用等型分量的投影和重数检验目标表示，核对次数界与对偶不变性。"),
    "BadCharHighestRootMarks": (
        "第 127 页，引理 11.2；第 163 页，定理 12.9",
        "核对最高根、根串和支撑高度，标出坏特征下必须单独处理的根系。"),
    "SplitExceptionalCartanData": (
        "第 125–127 页，§11；第 389 页，定理 25.5",
        "检查分裂例外群的 Cartan 数据、根序和编号，先复用已有权格与图作用结果。"),
    "JetLevelReduction": (
        "第 13–15 页，命题 2.4 的证明",
        "先核对新版附着参数的证明是否仍需有限阶特化。若需要，只衔接固定层截断与已有行列式引理，勿整段照搬旧证明。"),
}


def retarget(task):
    if (task.get("state") == "done" or task.get("paper_id") != "2612.0205v1"
            or task.get("module") not in OPEN_TARGETS):
        return task
    location, goal = OPEN_TARGETS[task["module"]]
    url = "https://jihaoliu.org/abs/2612.0205v2/"
    previous = {key: task[key] for key in ("paper_id", "source", "reference_url", "location", "goal")}
    return dict(task, source=url, reference_url=url, paper_id="2612.0205v2", archived=False,
                location="2612.0205v2 · 对照" + location + "（沿用原公告签名及验收条件）",
                goal=goal, original_spec=previous)
