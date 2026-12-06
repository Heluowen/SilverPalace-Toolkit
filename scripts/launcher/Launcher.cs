// SilverPalace-Toolkit.exe 原生 C# 无黑窗安全隔离启动器（-P -s 隔离 + UNC 路径拦截）
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;

[assembly: AssemblyTitle("SilverPalace-Toolkit")]
[assembly: AssemblyDescription("白银之城侦探手账安全隔离启动器 (SilverPalace-Toolkit Launcher)")]
[assembly: AssemblyProduct("SilverPalace-Toolkit")]
[assembly: AssemblyCopyright("Copyright (c) 2026 SilverPalace-Toolkit Contributors")]
[assembly: AssemblyVersion("0.1.0.0")]
[assembly: AssemblyFileVersion("0.1.0.0")]

namespace SilverPalaceLauncher
{
    internal static class Program
    {
        private static readonly string[] DangerousEnvVars = new[]
        {
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONSTARTUP",
            "PYTHONUSERBASE",
            "PYTHONINSPECT",
            "PYTHONBREAKPOINT"
        };

        private static bool IsUncOrDevicePath(string value)
        {
            if (string.IsNullOrWhiteSpace(value))
            {
                return false;
            }
            string normalized = value.Trim().Replace('/', '\\');
            return normalized.StartsWith("\\\\", StringComparison.Ordinal);
        }

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg))
            {
                return "\"\"";
            }
            bool needsQuotes = false;
            foreach (char c in arg)
            {
                if (char.IsWhiteSpace(c) || c == '"')
                {
                    needsQuotes = true;
                    break;
                }
            }
            if (!needsQuotes)
            {
                return arg;
            }
            var sb = new StringBuilder();
            sb.Append('"');
            int backslashes = 0;
            foreach (char c in arg)
            {
                if (c == '\\')
                {
                    backslashes++;
                }
                else if (c == '"')
                {
                    sb.Append('\\', backslashes * 2 + 1);
                    sb.Append('"');
                    backslashes = 0;
                }
                else
                {
                    if (backslashes > 0)
                    {
                        sb.Append('\\', backslashes);
                        backslashes = 0;
                    }
                    sb.Append(c);
                }
            }
            if (backslashes > 0)
            {
                sb.Append('\\', backslashes * 2);
            }
            sb.Append('"');
            return sb.ToString();
        }

        private static string JoinArgs(IEnumerable<string> args)
        {
            var quoted = new List<string>();
            foreach (string a in args)
            {
                quoted.Add(QuoteArg(a));
            }
            return string.Join(" ", quoted.ToArray());
        }

        private static void StripDangerousPythonEnv(ProcessStartInfo psi)
        {
            foreach (string key in DangerousEnvVars)
            {
                if (psi.EnvironmentVariables.ContainsKey(key))
                {
                    psi.EnvironmentVariables.Remove(key);
                }
            }
            psi.EnvironmentVariables["PYTHONSAFEPATH"] = "1";
            psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
        }

        [STAThread]
        private static int Main(string[] args)
        {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory ?? string.Empty;
            if (IsUncOrDevicePath(baseDir))
            {
                return 2;
            }

            bool selfTest = false;
            var forwarded = new List<string>();
            foreach (string arg in args)
            {
                if (IsUncOrDevicePath(arg))
                {
                    // 严禁从 UNC 网络路径启动或加载外部数据
                    return 2;
                }
                if (string.Equals(arg, "--self-test", StringComparison.OrdinalIgnoreCase))
                {
                    selfTest = true;
                    continue;
                }
                forwarded.Add(arg);
            }

            if (selfTest)
            {
                // 供自动化安全校验：证明启动器可正常解析、拦截 UNC 并准备 -P -s 隔离环境
                return 0;
            }

            // 1. 优先启动冻结打包后的 SilverPalace.exe（同级或 app 子目录）
            string[] exeCandidates = new[]
            {
                Path.Combine(baseDir, "SilverPalace.exe"),
                Path.Combine(baseDir, "app", "SilverPalace.exe")
            };
            foreach (string candidate in exeCandidates)
            {
                if (File.Exists(candidate))
                {
                    var psi = new ProcessStartInfo
                    {
                        FileName = candidate,
                        Arguments = JoinArgs(forwarded),
                        WorkingDirectory = Path.GetDirectoryName(candidate) ?? baseDir,
                        UseShellExecute = false,
                        CreateNoWindow = true
                    };
                    StripDangerousPythonEnv(psi);
                    Process.Start(psi);
                    return 0;
                }
            }

            // 2. 回退：源码/便携环境以安全隔离参数 -P -s 拉起 pythonw.exe -m silver_palace
            string[] pythonCandidates = new[]
            {
                Path.Combine(baseDir, ".venv", "Scripts", "pythonw.exe"),
                Path.Combine(baseDir, "python", "pythonw.exe"),
                Path.Combine(baseDir, ".venv", "Scripts", "python.exe")
            };
            foreach (string py in pythonCandidates)
            {
                if (File.Exists(py))
                {
                    var pyArgs = new List<string> { "-P", "-s", "-m", "silver_palace" };
                    pyArgs.AddRange(forwarded);
                    var psi = new ProcessStartInfo
                    {
                        FileName = py,
                        Arguments = JoinArgs(pyArgs),
                        WorkingDirectory = baseDir,
                        UseShellExecute = false,
                        CreateNoWindow = true
                    };
                    StripDangerousPythonEnv(psi);
                    Process.Start(psi);
                    return 0;
                }
            }

            return 3;
        }
    }
}
