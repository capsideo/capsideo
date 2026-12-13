# Snakemake Rule for samtools v1.25
# Generated automatically by Capsideo Engine (https://github.com/capsideo/capsideo)

rule samtools:
    input:
        reads = "data/samples/{sample}.fastq.gz"
    output:
        result = "results/samtools/{sample}.out"
    log:
        "logs/samtools/{sample}.log"
    threads: 4
    resources:
        mem_mb = 8000,
        time = "02:00:00"
    container:
        "docker://ghcr.io/capsideo/samtools:1.25"
    shell:
        """
        samtools \
            {input.reads} \
            -o {output.result} \
            > {log} 2>&1
        """
